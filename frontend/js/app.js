/* FrameVault v2.0 — Clean, Zero-Broken-Button Studio Controller */

(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const state = {
    sessionToken: null,
    activeTab: "library",
    photos: [],
    filter: "all",
    sort: "capture_desc",
    search: "",
    selectedIds: new Set(),
    lastClickedIndex: -1,
    loupeIndex: -1,
    compareItems: [],
    compareZoom: 1,
    comparePan: { x: 0, y: 0 },
    burstGroups: [],
    smartPlan: null,
    lastBatchIds: [],
    importParent: null,
    targetParent: null,
    targetCurrentPath: "",
    activeLoads: 0,
  };

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, type = "info") {
    const stack = $("toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 3200);
  }

  function setGlobalLoading(delta) {
    state.activeLoads = Math.max(0, state.activeLoads + delta);
    const bar = $("globalProgress");
    if (bar) bar.hidden = state.activeLoads === 0;
  }

  async function withButtonLoading(btn, loadingText, fn) {
    if (!btn) return fn();
    if (btn.disabled) return;
    const labelEl = btn.querySelector(".btn-label");
    const origText = labelEl ? labelEl.textContent : btn.textContent;
    btn.disabled = true;
    const spinner = document.createElement("span");
    spinner.className = "btn-spinner";
    btn.prepend(spinner);
    if (labelEl && loadingText) labelEl.textContent = loadingText;
    setGlobalLoading(1);
    try {
      return await fn();
    } catch (err) {
      showToast(err?.message || "Operation failed", "error");
    } finally {
      spinner.remove();
      if (labelEl) labelEl.textContent = origText;
      btn.disabled = false;
      setGlobalLoading(-1);
    }
  }

  async function ensureSessionToken() {
    if (state.sessionToken) return state.sessionToken;
    const res = await fetch("/api/session/token");
    if (!res.ok) throw new Error("Failed to establish local session");
    const data = await res.json();
    state.sessionToken = data.token;
    return state.sessionToken;
  }

  async function api(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = { ...(options.headers || {}) };
    if (options.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers["X-FrameVault-Token"] = await ensureSessionToken();
    }
    const res = await fetch(url, { ...options, method, headers });
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      throw new Error(data?.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  /* ---------------- Navigation ---------------- */
  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-pill").forEach((el) => {
      el.classList.toggle("active", el.dataset.tab === tab);
    });
    document.querySelectorAll(".tab-view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `tab-${tab}`);
    });
  }

  /* ---------------- Library & Curation ---------------- */
  async function loadStats() {
    const stats = await api("/api/library/stats");
    const total = stats.total_photos || 0;
    $("navTotalCount").textContent = String(total);
    $("cntAll").textContent = String(total);
    $("cntPick").textContent = String(stats.flags?.pick || 0);
    $("cntReject").textContent = String(stats.flags?.reject || 0);
    $("cntUnflagged").textContent = String(stats.flags?.unflagged || 0);
  }

  async function loadPhotos() {
    setGlobalLoading(1);
    try {
      const params = new URLSearchParams({ limit: "1000", sort: state.sort });
      if (state.filter === "pick" || state.filter === "reject" || state.filter === "unflagged") {
        params.set("flag", state.filter);
      } else if (state.filter === "top") {
        params.set("min_rating", "4");
      }
      if (state.search.trim()) {
        params.set("search", state.search.trim());
      }
      const data = await api(`/api/photos?${params.toString()}`);
      state.photos = data.items || [];
      // Remove stale selections
      const validIds = new Set(state.photos.map((p) => p.id));
      state.selectedIds.forEach((id) => {
        if (!validIds.has(id)) state.selectedIds.delete(id);
      });
      renderGrid();
      updateSelectionBar();
      await loadStats();
    } finally {
      setGlobalLoading(-1);
    }
  }

  function renderGrid() {
    const grid = $("photoGrid");
    const empty = $("emptyState");
    grid.innerHTML = "";

    if (!state.photos.length) {
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    const frag = document.createDocumentFragment();
    state.photos.forEach((p, idx) => {
      const card = document.createElement("div");
      const isSelected = state.selectedIds.has(p.id);
      card.className = `photo-card${isSelected ? " selected" : ""}${p.flag === "reject" ? " flag-reject" : ""}`;
      card.dataset.id = String(p.id);
      card.dataset.index = String(idx);

      const badges = [];
      if (p.is_raw) badges.push('<span class="badge badge-raw">RAW</span>');
      if (p.flag === "pick") badges.push('<span class="badge badge-pick">PICK</span>');
      if (p.flag === "reject") badges.push('<span class="badge badge-reject">REJECT</span>');
      if (p.technical_score != null) {
        badges.push(`<span class="badge badge-ai">${Math.round(p.technical_score * 100)}</span>`);
      }

      const stars = p.rating ? "★".repeat(p.rating) : "";
      card.innerHTML = `
        <div class="thumb-box">
          <img src="/api/photos/${p.id}/thumbnail" alt="${escapeHtml(p.filename)}" loading="lazy" />
          <div class="card-check">${isSelected ? "✓" : ""}</div>
          <div class="card-badges">${badges.join("")}</div>
        </div>
        <div class="card-meta">
          <span class="card-filename" title="${escapeHtml(p.filename)}">${escapeHtml(p.filename)}</span>
          <span class="card-stars">${stars}</span>
        </div>
      `;

      card.addEventListener("click", (e) => handleCardClick(idx, e));
      card.addEventListener("dblclick", () => openLoupe(idx));
      frag.appendChild(card);
    });
    grid.appendChild(frag);
  }

  function handleCardClick(idx, e) {
    const photo = state.photos[idx];
    if (!photo) return;
    const clickedCheck = Boolean(e.target.closest(".card-check"));

    if (e.shiftKey && state.lastClickedIndex >= 0) {
      const start = Math.min(state.lastClickedIndex, idx);
      const end = Math.max(state.lastClickedIndex, idx);
      for (let i = start; i <= end; i++) {
        state.selectedIds.add(state.photos[i].id);
      }
    } else if (e.ctrlKey || e.metaKey || clickedCheck) {
      if (state.selectedIds.has(photo.id)) state.selectedIds.delete(photo.id);
      else state.selectedIds.add(photo.id);
    } else {
      state.selectedIds.clear();
      state.selectedIds.add(photo.id);
    }
    state.lastClickedIndex = idx;
    syncGridSelectionVisuals();
    updateSelectionBar();
    if (!$("inspectorDrawer").hidden) renderInspector(photo.id);
  }

  function syncGridSelectionVisuals() {
    document.querySelectorAll(".photo-card").forEach((card) => {
      const id = Number(card.dataset.id);
      const sel = state.selectedIds.has(id);
      card.classList.toggle("selected", sel);
      const chk = card.querySelector(".card-check");
      if (chk) chk.textContent = sel ? "✓" : "";
    });
  }

  function updateSelectionBar() {
    const count = state.selectedIds.size;
    $("selCountNum").textContent = String(count);
    $("selectionBar").hidden = count === 0;
  }

  async function renderInspector(photoId) {
    const box = $("inspectorContent");
    if (!photoId) {
      box.innerHTML = '<p class="muted-text">Select a photo to inspect camera EXIF and AI quality metrics.</p>';
      return;
    }
    try {
      const p = await api(`/api/photos/${photoId}`);
      const m = p.metadata || {};
      const ai = p.ai_analysis || {};
      box.innerHTML = `
        <div class="meta-kv"><span>Filename</span><span>${escapeHtml(p.filename)}</span></div>
        <div class="meta-kv"><span>Dimensions</span><span>${p.width || "—"} × ${p.height || "—"}</span></div>
        <div class="meta-kv"><span>Format</span><span>${p.is_raw ? "RAW" : escapeHtml((p.extension || "").toUpperCase())}</span></div>
        <div class="meta-kv"><span>Camera</span><span>${escapeHtml(m.camera_model || "—")}</span></div>
        <div class="meta-kv"><span>Lens</span><span>${escapeHtml(m.lens_model || "—")}</span></div>
        <div class="meta-kv"><span>Exposure</span><span>${m.aperture ? "f/" + m.aperture : "—"} · ${escapeHtml(m.shutter_speed || "—")} · ISO ${m.iso || "—"}</span></div>
        <div class="meta-kv"><span>Flag / Rating</span><span>${escapeHtml(p.flag)} · ${p.rating || 0}★</span></div>
        <div class="meta-kv"><span>AI Quality</span><span>${ai.technical_score != null ? Math.round(ai.technical_score * 100) + "/100" : "Not analyzed"}</span></div>
        <div class="meta-kv"><span>Sharpness</span><span>${ai.sharpness_score != null ? Math.round(ai.sharpness_score * 100) + "/100" : "—"}</span></div>
        <div class="meta-kv"><span>Faces</span><span>${ai.face_count ?? "—"}</span></div>
      `;
    } catch {
      box.innerHTML = '<p class="muted-text">Unable to load photo details.</p>';
    }
  }

  async function batchCurate(payload, triggerBtn = null, label = "Saving...") {
    const ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    await withButtonLoading(triggerBtn, label, async () => {
      await api("/api/photos/batch/curation", {
        method: "PATCH",
        body: JSON.stringify({ photo_ids: ids, ...payload }),
      });
      await loadPhotos();
      showToast(`Updated ${ids.length} photo${ids.length > 1 ? "s" : ""}`, "success");
    });
  }

  /* ---------------- Delete Selected ---------------- */
  function openDeleteModal(idsOverride = null) {
    const ids = idsOverride || Array.from(state.selectedIds);
    if (!ids.length) {
      showToast("Select at least one photo first", "info");
      return;
    }
    $("deleteModal").dataset.targetIds = JSON.stringify(ids);
    $("deleteSummaryText").textContent = `You are about to remove ${ids.length} selected photo${ids.length > 1 ? "s" : ""}. Choose how you want to handle the files:`;
    $("deleteModal").hidden = false;
  }

  async function confirmDelete() {
    const raw = $("deleteModal").dataset.targetIds || "[]";
    const ids = JSON.parse(raw);
    const mode = document.querySelector('input[name="deleteMode"]:checked')?.value || "quarantine";
    await withButtonLoading($("btnConfirmDelete"), "Deleting...", async () => {
      await api("/api/photos/remove", {
        method: "POST",
        body: JSON.stringify({ photo_ids: ids, mode }),
      });
      ids.forEach((id) => state.selectedIds.delete(id));
      $("deleteModal").hidden = true;
      $("loupeOverlay").hidden = true;
      await loadPhotos();
      if (state.activeTab === "compare") {
        state.compareItems = state.compareItems.filter((item) => !ids.includes(item.id));
        renderCompareStage();
      }
      showToast(
        mode === "quarantine"
          ? `Moved ${ids.length} photo${ids.length > 1 ? "s" : ""} to FrameVault Trash`
          : `Removed ${ids.length} photo${ids.length > 1 ? "s" : ""} from library`,
        "success"
      );
    });
  }

  /* ---------------- Pro Side-by-Side Compare ---------------- */
  async function openCompare(photoIds, triggerBtn = null) {
    const ids = (photoIds || []).slice(0, 4);
    if (ids.length < 2) {
      showToast("Select 2 to 4 photos to compare side-by-side", "info");
      return;
    }
    await withButtonLoading(triggerBtn, "Comparing...", async () => {
      const data = await api("/api/photos/compare", {
        method: "POST",
        body: JSON.stringify({ photo_ids: ids }),
      });
      state.compareItems = data.items || [];
      state.compareZoom = 1;
      state.comparePan = { x: 0, y: 0 };
      syncZoomPresetButtons();
      switchTab("compare");
      renderCompareStage();
    });
  }

  async function loadSimilarBursts(triggerBtn = null) {
    await withButtonLoading(triggerBtn, "Scanning...", async () => {
      const data = await api("/api/curation/duplicates/near");
      state.burstGroups = data.groups || [];
      const strip = $("burstStrip");
      strip.innerHTML = "";
      if (!state.burstGroups.length) {
        showToast("No similar burst groups found yet", "info");
        return;
      }
      state.burstGroups.slice(0, 8).forEach((g, i) => {
        const btn = document.createElement("button");
        btn.className = "btn btn-subtle btn-sm";
        btn.textContent = `Burst ${i + 1} (${g.photos.length})`;
        btn.addEventListener("click", () => openCompare(g.photos.map((x) => x.id), btn));
        strip.appendChild(btn);
      });
      // Immediately open the first burst group
      await openCompare(state.burstGroups[0].photos.map((x) => x.id));
    });
  }

  function applyCompareTransform() {
    const { x, y } = state.comparePan;
    const z = state.compareZoom;
    document.querySelectorAll(".compare-viewport img").forEach((img) => {
      img.style.transform = `translate(${x}px, ${y}px) scale(${z})`;
    });
  }

  function syncZoomPresetButtons() {
    document.querySelectorAll(".zoom-preset").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.zoom) === state.compareZoom);
    });
  }

  function renderCompareStage() {
    const stage = $("compareStage");
    const empty = $("compareEmpty");
    if (!state.compareItems.length) {
      stage.hidden = true;
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    stage.hidden = false;
    stage.innerHTML = "";

    // Find sharpest / highest-scoring winner
    let winnerId = state.compareItems[0]?.id;
    let bestScore = -1;
    state.compareItems.forEach((it) => {
      const s = Number(it.sharpness_score || it.technical_score || 0);
      if (s > bestScore) {
        bestScore = s;
        winnerId = it.id;
      }
    });

    state.compareItems.forEach((item) => {
      const isWinner = item.id === winnerId && state.compareItems.length >= 2;
      const pane = document.createElement("div");
      pane.className = `compare-pane${isWinner ? " winner" : ""}`;

      const sharp = item.sharpness_score != null ? `${Math.round(item.sharpness_score * 100)}` : "—";
      const exposure = escapeHtml(item.exposure_status || "Normal");
      const flagLabel = item.flag === "pick" ? "✓ Picked" : item.flag === "reject" ? "✕ Rejected" : "Unflagged";

      pane.innerHTML = `
        <div class="compare-pane-head">
          <span class="compare-pane-name" title="${escapeHtml(item.filename)}">${escapeHtml(item.filename)}</span>
          ${isWinner ? '<span class="winner-tag">★ Sharpest</span>' : ""}
        </div>
        <div class="compare-viewport">
          <img src="/api/photos/${item.id}/preview" alt="${escapeHtml(item.filename)}" draggable="false" />
        </div>
        <div class="compare-metrics">
          <span>Sharpness: <strong>${sharp}</strong></span>
          <span>Exposure: <strong>${exposure}</strong></span>
          <span>Status: <strong>${flagLabel}</strong></span>
        </div>
        <div class="compare-pane-actions">
          <div style="display:flex;gap:6px;">
            <button class="btn btn-subtle btn-sm cmp-pick">✓ Pick</button>
            <button class="btn btn-subtle btn-sm cmp-reject">✕ Reject</button>
          </div>
          <button class="btn btn-danger btn-sm cmp-delete">Delete</button>
        </div>
      `;

      // Synchronized pan via mouse drag + wheel zoom
      const vp = pane.querySelector(".compare-viewport");
      let dragging = false;
      let startX = 0;
      let startY = 0;
      vp.addEventListener("mousedown", (e) => {
        dragging = true;
        startX = e.clientX - state.comparePan.x;
        startY = e.clientY - state.comparePan.y;
      });
      window.addEventListener("mousemove", (e) => {
        if (!dragging) return;
        state.comparePan.x = e.clientX - startX;
        state.comparePan.y = e.clientY - startY;
        applyCompareTransform();
      });
      window.addEventListener("mouseup", () => {
        dragging = false;
      });
      vp.addEventListener("wheel", (e) => {
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.35 : -0.35;
        state.compareZoom = Math.min(4, Math.max(1, Number((state.compareZoom + delta).toFixed(2))));
        if (state.compareZoom === 1) state.comparePan = { x: 0, y: 0 };
        syncZoomPresetButtons();
        applyCompareTransform();
      }, { passive: false });

      pane.querySelector(".cmp-pick").addEventListener("click", async (e) => {
        await withButtonLoading(e.currentTarget, "...", async () => {
          await api(`/api/photos/${item.id}/curation`, {
            method: "PATCH",
            body: JSON.stringify({ flag: "pick" }),
          });
          item.flag = "pick";
          renderCompareStage();
          await loadPhotos();
        });
      });

      pane.querySelector(".cmp-reject").addEventListener("click", async (e) => {
        await withButtonLoading(e.currentTarget, "...", async () => {
          await api(`/api/photos/${item.id}/curation`, {
            method: "PATCH",
            body: JSON.stringify({ flag: "reject" }),
          });
          item.flag = "reject";
          renderCompareStage();
          await loadPhotos();
        });
      });

      pane.querySelector(".cmp-delete").addEventListener("click", () => openDeleteModal([item.id]));
      stage.appendChild(pane);
    });

    applyCompareTransform();
  }

  /* ---------------- Smart Auto-Organize ---------------- */
  async function runSmartAnalyze() {
    await withButtonLoading($("btnSmartAnalyze"), "Analyzing event...", async () => {
      const data = await api("/api/smart-organize/analyze", {
        method: "POST",
        body: JSON.stringify({}),
      });
      if (data.empty) {
        showToast("Import photos first before running Smart Auto-Organize", "info");
        return;
      }
      state.smartPlan = data;
      $("smartOrgEmpty").hidden = true;
      $("smartOrgPlan").hidden = false;
      $("smartOrgResult").hidden = true;

      $("detectedEventType").textContent = data.detected_event_type;
      $("detectedConfidence").textContent = `${Math.round((data.confidence || 0.75) * 100)}% confidence`;
      $("detectedReasoning").textContent = data.reasoning || "";
      $("orgEventName").value = data.suggested_event_name || "Organized_Event";
      $("orgTargetRoot").value = data.target_root_suggestion || "";

      const cards = $("phaseCards");
      cards.innerHTML = "";
      (data.phases || []).forEach((ph) => {
        const card = document.createElement("div");
        card.className = "phase-card";
        const thumbs = (ph.sample_photo_ids || [])
          .map((pid) => `<img src="/api/photos/${pid}/thumbnail" alt="" loading="lazy" />`)
          .join("");
        card.innerHTML = `
          <div class="phase-folder-name">${escapeHtml(ph.folder_name)}</div>
          <div class="phase-count">${ph.photo_count} photo${ph.photo_count === 1 ? "" : "s"}</div>
          <div class="phase-thumbs">${thumbs}</div>
        `;
        cards.appendChild(card);
      });

      showToast(`Detected "${data.detected_event_type}" across ${data.total_photos} photos`, "success");
    });
  }

  async function runSmartExecute() {
    if (!state.smartPlan) return;
    const targetRoot = $("orgTargetRoot").value.trim();
    const eventFolderName = $("orgEventName").value.trim();
    const operation = document.querySelector('input[name="orgOp"]:checked')?.value || "copy";
    const includeRejected = $("orgIncludeRejected").checked;

    if (!targetRoot) {
      showToast("Please choose a destination folder", "error");
      return;
    }

    let confirmMove = false;
    if (operation === "move") {
      confirmMove = window.confirm("Move original files into the new event folders? (You can still Undo right after.)");
      if (!confirmMove) return;
    }

    await withButtonLoading($("btnSmartExecute"), "Organizing folders...", async () => {
      const res = await api("/api/smart-organize/execute", {
        method: "POST",
        body: JSON.stringify({
          target_root: targetRoot,
          event_folder_name: eventFolderName,
          phases: state.smartPlan.phases,
          operation,
          confirm_move: confirmMove,
          include_rejected: includeRejected,
        }),
      });
      state.lastBatchIds = res.batch_ids || [];
      $("btnSmartRollback").hidden = state.lastBatchIds.length === 0;
      const box = $("smartOrgResult");
      box.hidden = false;
      const folderList = (res.folders || [])
        .map((f) => `${escapeHtml(f.folder_name)} (${f.photo_count})`)
        .join(" · ");
      box.innerHTML = `<strong>Done!</strong> Organized <strong>${res.total_organized}</strong> photos into <code>${escapeHtml(res.event_dir)}</code><br/>${folderList}`;
      showToast(`Organized ${res.total_organized} photos into folders`, "success");
    });
  }

  async function runSmartRollback() {
    if (!state.lastBatchIds.length) return;
    await withButtonLoading($("btnSmartRollback"), "Undoing...", async () => {
      await api("/api/smart-organize/rollback", {
        method: "POST",
        body: JSON.stringify({ batch_ids: state.lastBatchIds }),
      });
      state.lastBatchIds = [];
      $("btnSmartRollback").hidden = true;
      $("smartOrgResult").hidden = true;
      showToast("Last folder organization rolled back safely", "success");
    });
  }

  /* ---------------- Folder Browser & Import ---------------- */
  async function browseDirectory(pathVal, mode) {
    const query = pathVal ? `?path=${encodeURIComponent(pathVal)}` : "";
    const data = await api(`/api/filesystem/browse${query}`);
    if (mode === "import") {
      state.importParent = data.parent || null;
      $("importBrowser").hidden = false;
      $("importBrowserPath").textContent = data.current_path || "";
      $("importPathInput").value = data.current_path || "";
      const list = $("importBrowserList");
      list.innerHTML = "";
      (data.entries || []).filter((e) => e.is_dir).forEach((entry) => {
        const li = document.createElement("li");
        li.textContent = `📁 ${entry.name}`;
        li.addEventListener("click", () => browseDirectory(entry.path, "import"));
        list.appendChild(li);
      });
    } else {
      state.targetParent = data.parent || null;
      state.targetCurrentPath = data.current_path || "";
      $("targetBrowserPath").textContent = state.targetCurrentPath;
      const list = $("targetBrowserList");
      list.innerHTML = "";
      (data.entries || []).filter((e) => e.is_dir).forEach((entry) => {
        const li = document.createElement("li");
        li.textContent = `📁 ${entry.name}`;
        li.addEventListener("click", () => browseDirectory(entry.path, "target"));
        list.appendChild(li);
      });
    }
  }

  async function startImport() {
    const sourcePath = $("importPathInput").value.trim();
    if (!sourcePath) {
      showToast("Enter or browse a folder path to import", "error");
      return;
    }
    const recursive = $("importRecursive").checked;
    const autoOrgAfter = $("importAutoOrganizeAfter").checked;

    await withButtonLoading($("btnStartImport"), "Importing...", async () => {
      const job = await api("/api/imports", {
        method: "POST",
        body: JSON.stringify({ source_path: sourcePath, mode: "reference", recursive }),
      });

      // Poll until completed
      let status = job.status;
      while (status === "queued" || status === "running") {
        await new Promise((r) => setTimeout(r, 350));
        const polled = await api(`/api/imports/${job.id ?? job.job_id}`);
        status = polled.status;
        if (status === "failed") throw new Error(polled.error_message || "Import failed");
      }

      $("importModal").hidden = true;
      await loadPhotos();
      showToast("Photos imported successfully", "success");
      if (autoOrgAfter) {
        switchTab("organize");
        await runSmartAnalyze();
      }
    });
  }

  /* ---------------- Loupe Lightbox ---------------- */
  function openLoupe(idx) {
    const photo = state.photos[idx];
    if (!photo) return;
    state.loupeIndex = idx;
    $("loupeFilename").textContent = photo.filename;
    $("loupeExifSummary").textContent = `${photo.width || "?"}×${photo.height || "?"} · ${photo.flag.toUpperCase()} · ${photo.rating || 0}★`;
    $("loupeImg").src = `/api/photos/${photo.id}/preview`;
    $("loupeCanvas").classList.remove("zoomed");
    $("loupeOverlay").hidden = false;
  }

  function stepLoupe(delta) {
    if ($("loupeOverlay").hidden || !state.photos.length) return;
    const next = (state.loupeIndex + delta + state.photos.length) % state.photos.length;
    openLoupe(next);
  }

  /* ---------------- Wire Every Button Cleanly ---------------- */
  function bindEvents() {
    // Top tabs
    document.querySelectorAll(".nav-pill").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Search (debounced)
    let searchTimer = null;
    $("searchInput").addEventListener("input", (e) => {
      state.search = e.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadPhotos(), 220);
    });

    // Quick AI Analyze button
    $("btnRunAIQuick").addEventListener("click", () => {
      withButtonLoading($("btnRunAIQuick"), "Analyzing...", async () => {
        const res = await api("/api/ai/analyze", { method: "POST", body: JSON.stringify({}) });
        await loadPhotos();
        showToast(`AI analyzed ${res.analyzed || 0} photos`, "success");
      });
    });

    // Filter pills
    document.querySelectorAll("#filterPills .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.querySelectorAll("#filterPills .chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        state.filter = chip.dataset.filter;
        loadPhotos();
      });
    });

    // Sort & grid size
    $("sortSelect").addEventListener("change", (e) => {
      state.sort = e.target.value;
      loadPhotos();
    });
    $("thumbSizeSlider").addEventListener("input", (e) => {
      $("photoGrid").style.setProperty("--thumb-size", `${e.target.value}px`);
    });

    // Quick selection buttons
    $("btnSelectAll").addEventListener("click", () => {
      state.photos.forEach((p) => state.selectedIds.add(p.id));
      syncGridSelectionVisuals();
      updateSelectionBar();
    });
    $("btnSelectRejected").addEventListener("click", () => {
      state.selectedIds.clear();
      state.photos.filter((p) => p.flag === "reject").forEach((p) => state.selectedIds.add(p.id));
      syncGridSelectionVisuals();
      updateSelectionBar();
      if (!state.selectedIds.size) showToast("No rejected photos in current view", "info");
    });

    // Inspector toggle
    $("btnToggleInspector").addEventListener("click", () => {
      const drawer = $("inspectorDrawer");
      drawer.hidden = !drawer.hidden;
      if (!drawer.hidden) {
        const firstId = Array.from(state.selectedIds)[0] || state.photos[0]?.id;
        renderInspector(firstId);
      }
    });
    $("btnCloseInspector").addEventListener("click", () => {
      $("inspectorDrawer").hidden = true;
    });

    // Floating Selection Bar actions
    $("btnSelPick").addEventListener("click", () => batchCurate({ flag: "pick" }, $("btnSelPick"), "Picking..."));
    $("btnSelReject").addEventListener("click", () => batchCurate({ flag: "reject" }, $("btnSelReject"), "Rejecting..."));
    $("btnSelUnflag").addEventListener("click", () => batchCurate({ flag: "unflagged" }, $("btnSelUnflag"), "Clearing..."));
    document.querySelectorAll("#selStars button").forEach((btn) => {
      btn.addEventListener("click", () => batchCurate({ rating: Number(btn.dataset.star) }));
    });
    $("btnSelCompare").addEventListener("click", () => openCompare(Array.from(state.selectedIds), $("btnSelCompare")));
    $("btnSelDelete").addEventListener("click", () => openDeleteModal());
    $("btnSelClear").addEventListener("click", () => {
      state.selectedIds.clear();
      syncGridSelectionVisuals();
      updateSelectionBar();
    });

    // Compare controls
    $("btnLoadBursts").addEventListener("click", () => loadSimilarBursts($("btnLoadBursts")));
    $("btnCompareAutoBursts").addEventListener("click", () => loadSimilarBursts($("btnCompareAutoBursts")));
    $("btnCompareGoLibrary").addEventListener("click", () => switchTab("library"));
    document.querySelectorAll(".zoom-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.compareZoom = Number(btn.dataset.zoom);
        if (state.compareZoom === 1) state.comparePan = { x: 0, y: 0 };
        syncZoomPresetButtons();
        applyCompareTransform();
      });
    });
    $("btnCompareResetPan").addEventListener("click", () => {
      state.compareZoom = 1;
      state.comparePan = { x: 0, y: 0 };
      syncZoomPresetButtons();
      applyCompareTransform();
    });

    // Smart Auto-Organize controls
    $("btnSmartAnalyze").addEventListener("click", runSmartAnalyze);
    $("btnSmartExecute").addEventListener("click", runSmartExecute);
    $("btnSmartRollback").addEventListener("click", runSmartRollback);
    $("btnBrowseOrgTarget").addEventListener("click", async () => {
      $("targetBrowserModal").hidden = false;
      await browseDirectory($("orgTargetRoot").value.trim() || null, "target");
    });
    $("btnCloseTargetBrowser").addEventListener("click", () => { $("targetBrowserModal").hidden = true; });
    $("btnCancelTargetBrowser").addEventListener("click", () => { $("targetBrowserModal").hidden = true; });
    $("btnTargetUp").addEventListener("click", () => browseDirectory(state.targetParent, "target"));
    $("btnSelectTargetFolder").addEventListener("click", () => {
      if (state.targetCurrentPath) $("orgTargetRoot").value = state.targetCurrentPath;
      $("targetBrowserModal").hidden = true;
    });

    // Import Modal
    const openImport = () => { $("importModal").hidden = false; };
    $("btnOpenImport").addEventListener("click", openImport);
    $("btnEmptyImport").addEventListener("click", openImport);
    $("btnCloseImport").addEventListener("click", () => { $("importModal").hidden = true; });
    $("btnCancelImport").addEventListener("click", () => { $("importModal").hidden = true; });
    $("btnBrowseImport").addEventListener("click", () => browseDirectory($("importPathInput").value.trim() || null, "import"));
    $("btnImportUp").addEventListener("click", () => browseDirectory(state.importParent, "import"));
    $("btnStartImport").addEventListener("click", startImport);

    // Delete Modal
    $("btnCloseDelete").addEventListener("click", () => { $("deleteModal").hidden = true; });
    $("btnCancelDelete").addEventListener("click", () => { $("deleteModal").hidden = true; });
    $("btnConfirmDelete").addEventListener("click", confirmDelete);

    // Loupe Controls
    $("btnCloseLoupe").addEventListener("click", () => { $("loupeOverlay").hidden = true; });
    $("btnLoupePrev").addEventListener("click", () => stepLoupe(-1));
    $("btnLoupeNext").addEventListener("click", () => stepLoupe(1));
    $("btnLoupeZoom").addEventListener("click", () => { $("loupeCanvas").classList.toggle("zoomed"); });
    $("btnLoupePick").addEventListener("click", async () => {
      const p = state.photos[state.loupeIndex];
      if (!p) return;
      await withButtonLoading($("btnLoupePick"), "...", async () => {
        await api(`/api/photos/${p.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "pick" }) });
        await loadPhotos();
        openLoupe(state.loupeIndex);
      });
    });
    $("btnLoupeReject").addEventListener("click", async () => {
      const p = state.photos[state.loupeIndex];
      if (!p) return;
      await withButtonLoading($("btnLoupeReject"), "...", async () => {
        await api(`/api/photos/${p.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "reject" }) });
        await loadPhotos();
        openLoupe(state.loupeIndex);
      });
    });
    $("btnLoupeDelete").addEventListener("click", () => {
      const p = state.photos[state.loupeIndex];
      if (p) openDeleteModal([p.id]);
    });

    // Keyboard shortcuts (P = Pick, X = Reject, U = Unflag, 1-5 = Rating, C = Compare, Del = Delete, Esc = Close)
    document.addEventListener("keydown", (e) => {
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if (e.key === "Escape") {
        $("loupeOverlay").hidden = true;
        $("importModal").hidden = true;
        $("deleteModal").hidden = true;
        $("targetBrowserModal").hidden = true;
        return;
      }
      if (!$("loupeOverlay").hidden) {
        if (e.key === "ArrowRight") stepLoupe(1);
        if (e.key === "ArrowLeft") stepLoupe(-1);
        if (e.key.toLowerCase() === "p") $("btnLoupePick").click();
        if (e.key.toLowerCase() === "x") $("btnLoupeReject").click();
        return;
      }
      if (state.activeTab === "library" && state.selectedIds.size > 0) {
        const k = e.key.toLowerCase();
        if (k === "p") batchCurate({ flag: "pick" });
        else if (k === "x") batchCurate({ flag: "reject" });
        else if (k === "u") batchCurate({ flag: "unflagged" });
        else if (k === "c" && state.selectedIds.size >= 2) openCompare(Array.from(state.selectedIds));
        else if (["1", "2", "3", "4", "5"].includes(k)) batchCurate({ rating: Number(k) });
        else if (e.key === "Delete" || e.key === "Backspace") openDeleteModal();
      }
    });
  }

  async function init() {
    bindEvents();
    try {
      await ensureSessionToken();
      await loadPhotos();
    } catch (err) {
      showToast(err?.message || "Failed to connect to FrameVault engine", "error");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
