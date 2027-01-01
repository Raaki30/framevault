/* FrameVault v3.0 — Professional Desktop Photo Curation & DAM Controller */

(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const state = {
    sessionToken: null,
    activeView: "library",
    libraryFilter: "all",
    activeFolder: null,
    activeCollectionId: null,
    formatFilter: "all",
    minRating: 0,
    sort: "capture_desc",
    search: "",
    groupByDate: false,
    viewMode: "grid", // grid | filmstrip
    photos: [],
    selectedIds: new Set(),
    lastClickedIndex: -1,
    // Loupe state
    loupeIndex: -1,
    loupeZoom: 1,
    loupeRotate: 0,
    loupePan: { x: 0, y: 0 },
    // AI Culling state
    cullingData: null,
    activeCullCat: "recommended_picks",
    // Compare state
    compareItems: [],
    compareZoom: 1,
    comparePan: { x: 0, y: 0 },
    // Organize state
    smartPlan: null,
    lastBatchIds: [],
    // Folder browser fallback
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

  function formatBytes(bytes) {
    if (!bytes) return "—";
    const units = ["B", "KB", "MB", "GB"];
    let v = Number(bytes);
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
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
    try { data = await res.json(); } catch { data = null; }
    if (!res.ok) throw new Error(data?.detail || `Request failed (${res.status})`);
    return data;
  }

  /* ---------------- Native Windows Explorer Picker ---------------- */
  async function pickFolderNativeFirst(title, initialDir, fallbackBrowserMode) {
    // 1. Native PyWebView Windows dialog (when running inside FrameVault.exe WebView2)
    if (window.pywebview?.api?.pick_folder) {
      try {
        const res = await window.pywebview.api.pick_folder();
        if (res && !res.cancelled && res.path) return res.path;
        return null;
      } catch {
        // fall through to backend native dialog
      }
    }
    // 2. Native Windows Explorer dialog via backend (works even in Edge --app mode on Windows!)
    try {
      const res = await api("/api/native/pick-folder", {
        method: "POST",
        body: JSON.stringify({ title, initial_dir: initialDir || null }),
      });
      if (res.supported) {
        return res.cancelled ? null : res.path;
      }
    } catch {
      // fall through
    }
    // 3. Fallback directory browser only on non-Windows environments
    if (fallbackBrowserMode === "import") {
      await browseDirectory(initialDir || null, "import");
    } else if (fallbackBrowserMode === "target") {
      $("targetBrowserModal").hidden = false;
      await browseDirectory(initialDir || null, "target");
    }
    return null;
  }

  /* ---------------- View Switching ---------------- */
  function switchView(viewName, titleText = null) {
    state.activeView = viewName;
    document.querySelectorAll(".workspace-view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    if (titleText) $("pageTitle").textContent = titleText;
    if (viewName === "culling") loadAICullingOverview();
  }

  function setActiveNav(el) {
    document.querySelectorAll(".sidebar .nav-item").forEach((n) => n.classList.remove("active"));
    if (el) el.classList.add("active");
  }

  /* ---------------- Library, Collections & Folders ---------------- */
  async function loadSidebarMetadata() {
    const [stats, cols] = await Promise.all([
      api("/api/library/stats"),
      api("/api/collections").catch(() => []),
    ]);
    $("cntAll").textContent = String(stats.total_photos || 0);
    $("cntPick").textContent = String(stats.flags?.pick || 0);
    $("cntReject").textContent = String(stats.flags?.reject || 0);

    // Render Collections
    const colBox = $("collectionsList");
    colBox.innerHTML = "";
    (Array.isArray(cols) ? cols : []).forEach((c) => {
      const btn = document.createElement("button");
      btn.className = `nav-item${state.activeCollectionId === c.id ? " active" : ""}`;
      btn.innerHTML = `<span>${escapeHtml(c.name)}</span><span class="nav-badge">${c.photo_count ?? 0}</span>`;
      btn.addEventListener("click", () => {
        state.activeCollectionId = c.id;
        state.activeFolder = null;
        state.libraryFilter = "collection";
        setActiveNav(btn);
        switchView("library", `Collection: ${c.name}`);
        loadPhotos();
      });
      colBox.appendChild(btn);
    });

    // Render Folders
    const folderBox = $("foldersList");
    folderBox.innerHTML = "";
    (stats.folders || []).slice(0, 15).forEach((f) => {
      const dirPath = f.directory_path || "";
      const shortName = dirPath.split(/[\\/]/).filter(Boolean).pop() || dirPath;
      const btn = document.createElement("button");
      btn.className = `nav-item${state.activeFolder === dirPath ? " active" : ""}`;
      btn.title = dirPath;
      btn.innerHTML = `<span>📁 ${escapeHtml(shortName)}</span><span class="nav-badge">${f.count || 0}</span>`;
      btn.addEventListener("click", () => {
        state.activeFolder = dirPath;
        state.activeCollectionId = null;
        state.libraryFilter = "folder";
        setActiveNav(btn);
        switchView("library", shortName);
        loadPhotos();
      });
      folderBox.appendChild(btn);
    });
  }

  async function loadPhotos() {
    setGlobalLoading(1);
    try {
      let items = [];
      if (state.activeCollectionId) {
        const res = await api(`/api/collections/${state.activeCollectionId}/photos`);
        items = res.items || res || [];
      } else {
        const params = new URLSearchParams({ limit: "1000", sort: state.sort });
        if (state.libraryFilter === "pick" || state.libraryFilter === "reject") {
          params.set("flag", state.libraryFilter);
        }
        if (state.activeFolder) params.set("directory", state.activeFolder);
        if (state.minRating > 0) params.set("min_rating", String(state.minRating));
        if (state.search.trim()) params.set("search", state.search.trim());
        const data = await api(`/api/photos?${params.toString()}`);
        items = data.items || [];
      }

      if (state.formatFilter === "raw") items = items.filter((p) => p.is_raw);
      else if (state.formatFilter === "standard") items = items.filter((p) => !p.is_raw);
      if (state.libraryFilter === "recent") items = items.slice(0, 60);

      state.photos = items;
      const validIds = new Set(state.photos.map((p) => p.id));
      state.selectedIds.forEach((id) => { if (!validIds.has(id)) state.selectedIds.delete(id); });

      renderGrid();
      updateSelectionBar();
      await loadSidebarMetadata();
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
      $("filmstripStage").hidden = true;
      return;
    }
    empty.hidden = true;
    $("filmstripStage").hidden = state.viewMode !== "filmstrip";
    $("gridScrollArea").classList.toggle("filmstrip-mode", state.viewMode === "filmstrip");

    const frag = document.createDocumentFragment();
    let lastDate = null;

    state.photos.forEach((p, idx) => {
      if (state.groupByDate && state.viewMode === "grid") {
        const dStr = (p.captured_at || p.imported_at || "Unknown Date").slice(0, 10);
        if (dStr !== lastDate) {
          lastDate = dStr;
          const hdr = document.createElement("div");
          hdr.className = "date-group-header";
          hdr.textContent = dStr;
          frag.appendChild(hdr);
        }
      }

      const card = document.createElement("div");
      const sel = state.selectedIds.has(p.id);
      card.className = `photo-card${sel ? " selected" : ""}${p.flag === "reject" ? " flag-reject" : ""}`;
      card.dataset.id = String(p.id);

      const badges = [];
      if (p.is_raw) badges.push('<span class="badge badge-raw">RAW</span>');
      if (p.flag === "pick") badges.push('<span class="badge badge-pick">PICK</span>');
      if (p.flag === "reject") badges.push('<span class="badge badge-reject">REJECT</span>');
      const stars = p.rating ? "★".repeat(p.rating) : "";
      const colorStrip = p.color_label ? `<div class="color-strip ${escapeHtml(p.color_label)}"></div>` : "";

      card.innerHTML = `
        <div class="thumb-box">
          <img src="/api/photos/${p.id}/thumbnail" alt="${escapeHtml(p.filename)}" loading="lazy" />
          <div class="card-check">${sel ? "✓" : ""}</div>
          <div class="card-badges">${badges.join("")}</div>
        </div>
        ${colorStrip}
        <div class="card-meta">
          <span class="card-filename" title="${escapeHtml(p.filename)}">${escapeHtml(p.filename)}</span>
          <span class="card-stars">${stars}</span>
        </div>
      `;

      card.addEventListener("click", (e) => handlePhotoSelect(idx, e));
      card.addEventListener("dblclick", () => openLoupe(idx));
      frag.appendChild(card);
    });

    grid.appendChild(frag);
    if (state.viewMode === "filmstrip") updateFilmstripPreview();
  }

  function updateFilmstripPreview() {
    const firstId = Array.from(state.selectedIds)[0] || state.photos[0]?.id;
    const p = state.photos.find((x) => x.id === firstId) || state.photos[0];
    if (!p) return;
    $("filmstripMainImg").src = `/api/photos/${p.id}/preview`;
    const fn = p.filename || "";
    $("filmstripCaptionName").textContent = `${fn} · ${p.width || "?"}×${p.height || "?"}`;
  }

  function handlePhotoSelect(idx, e) {
    const photo = state.photos[idx];
    if (!photo) return;
    const clickedCheck = Boolean(e.target.closest(".card-check"));

    if (e.shiftKey && state.lastClickedIndex >= 0) {
      const s = Math.min(state.lastClickedIndex, idx);
      const end = Math.max(state.lastClickedIndex, idx);
      for (let i = s; i <= end; i++) state.selectedIds.add(state.photos[i].id);
    } else if (e.ctrlKey || e.metaKey || clickedCheck) {
      if (state.selectedIds.has(photo.id)) state.selectedIds.delete(photo.id);
      else state.selectedIds.add(photo.id);
    } else {
      state.selectedIds.clear();
      state.selectedIds.add(photo.id);
    }
    state.lastClickedIndex = idx;
    syncSelectionVisuals();
    updateSelectionBar();
    if (state.viewMode === "filmstrip") updateFilmstripPreview();
    if (!$("inspectorDrawer").hidden) renderInspector(photo.id);
  }

  function syncSelectionVisuals() {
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

  /* ---------------- Rich Collapsible Inspector ---------------- */
  async function renderInspector(photoId, cullItemOverride = null) {
    const box = $("inspectorContent");
    if (!photoId) {
      box.innerHTML = '<p class="muted">Select a photograph to inspect metadata and AI analysis.</p>';
      return;
    }
    try {
      const p = await api(`/api/photos/${photoId}`);
      const m = p.metadata || {};
      const ai = p.ai_analysis || {};
      const cullItem = cullItemOverride || state.cullingData?.items?.find((x) => x.id === photoId);
      const reason = cullItem?.explanation || ai.reasoning || "Not analyzed yet. Run AI Culling for full diagnostics.";
      const conf = cullItem ? `${Math.round(cullItem.confidence * 100)}% (${cullItem.confidence_label})` : "—";

      box.innerHTML = `
        <details class="insp-section" open>
          <summary>AI Assessment</summary>
          <div class="insp-rows">
            <div class="ai-reason-box">${escapeHtml(reason)}</div>
            <div class="meta-kv"><span>Confidence</span><span>${escapeHtml(conf)}</span></div>
            <div class="meta-kv"><span>Sharpness</span><span>${ai.sharpness_score != null ? Math.round(ai.sharpness_score * 100) + "/100" : "—"}</span></div>
            <div class="meta-kv"><span>Exposure</span><span>${escapeHtml(ai.exposure_status || "—")}</span></div>
            <div class="meta-kv"><span>Composition</span><span>${ai.composition_score != null ? Math.round(ai.composition_score * 100) + "/100" : "—"}</span></div>
            <div class="meta-kv"><span>Faces / Eyes</span><span>${ai.face_count ?? 0} ${ai.closed_eyes_detected ? "(Closed eyes)" : ""}</span></div>
          </div>
        </details>

        <details class="insp-section" open>
          <summary>Camera &amp; EXIF</summary>
          <div class="insp-rows">
            <div class="meta-kv"><span>Camera</span><span>${escapeHtml([m.camera_make, m.camera_model].filter(Boolean).join(" ") || "—")}</span></div>
            <div class="meta-kv"><span>Lens</span><span>${escapeHtml(m.lens_model || "—")}</span></div>
            <div class="meta-kv"><span>Focal Length</span><span>${m.focal_length ? m.focal_length + " mm" : "—"}</span></div>
            <div class="meta-kv"><span>Aperture</span><span>${m.aperture ? "f/" + m.aperture : "—"}</span></div>
            <div class="meta-kv"><span>Shutter</span><span>${escapeHtml(m.shutter_speed || "—")}</span></div>
            <div class="meta-kv"><span>ISO</span><span>${m.iso || "—"}</span></div>
          </div>
        </details>

        <details class="insp-section" open>
          <summary>Capture &amp; File Info</summary>
          <div class="insp-rows">
            <div class="meta-kv"><span>Filename</span><span>${escapeHtml(p.filename)}</span></div>
            <div class="meta-kv"><span>Captured</span><span>${escapeHtml(m.captured_at || p.imported_at || "—")}</span></div>
            <div class="meta-kv"><span>Dimensions</span><span>${p.width || "—"} × ${p.height || "—"}</span></div>
            <div class="meta-kv"><span>Format / Size</span><span>${p.is_raw ? "RAW" : escapeHtml((p.extension || "").toUpperCase())} · ${formatBytes(p.file_size)}</span></div>
            <div class="meta-kv"><span>Status</span><span>${escapeHtml(p.flag)} · ${p.rating || 0}★</span></div>
            <div class="meta-kv"><span>Path</span><span title="${escapeHtml(p.original_path)}">${escapeHtml(p.directory_path || "—")}</span></div>
          </div>
        </details>
      `;
    } catch {
      box.innerHTML = '<p class="muted">Unable to load photo metadata.</p>';
    }
  }

  /* ---------------- 10-Category Explainable AI Culling ---------------- */
  async function loadAICullingOverview() {
    setGlobalLoading(1);
    try {
      state.cullingData = await api("/api/ai-culling/overview");
      renderCullingWorkspace();
    } finally {
      setGlobalLoading(-1);
    }
  }

  async function runAICullingAnalysis() {
    await withButtonLoading($("btnRunAICulling"), "Analyzing library...", async () => {
      state.cullingData = await api("/api/ai-culling/run", {
        method: "POST",
        body: JSON.stringify({ force: false }),
      });
      renderCullingWorkspace();
      await loadPhotos();
      showToast(`AI Culling categorized ${state.cullingData.total_photos} photos into 10 groups`, "success");
    });
  }

  function renderCullingWorkspace() {
    const data = state.cullingData;
    const rail = $("cullCategoryRail");
    const grid = $("cullGrid");
    if (!data) return;

    rail.innerHTML = "";
    (data.categories || []).forEach((cat) => {
      const btn = document.createElement("button");
      btn.className = `cull-cat-btn${cat.id === state.activeCullCat ? " active" : ""}`;
      btn.innerHTML = `<span>${escapeHtml(cat.label)}</span><span class="nav-badge">${cat.count}</span>`;
      btn.addEventListener("click", () => {
        state.activeCullCat = cat.id;
        renderCullingWorkspace();
      });
      rail.appendChild(btn);
    });

    const activeCat = (data.categories || []).find((c) => c.id === state.activeCullCat) || data.categories?.[0];
    if (!activeCat) return;
    $("cullCatTitle").textContent = `${activeCat.label} (${activeCat.count})`;
    $("cullCatDesc").textContent = activeCat.desc;

    const idSet = new Set(activeCat.photo_ids || []);
    const catItems = (data.items || []).filter((it) => idSet.has(it.id));
    grid.innerHTML = "";

    if (!catItems.length) {
      grid.innerHTML = '<p class="muted">No photographs in this diagnostic category.</p>';
      return;
    }

    catItems.forEach((it) => {
      const card = document.createElement("div");
      const sel = state.selectedIds.has(it.id);
      card.className = `photo-card${sel ? " selected" : ""}${it.flag === "reject" ? " flag-reject" : ""}`;
      card.dataset.id = String(it.id);

      const recBadge =
        it.ai_recommendation === "keep"
          ? '<span class="badge badge-keep">KEEP</span>'
          : it.ai_recommendation === "reject"
          ? '<span class="badge badge-reject">REJECT</span>'
          : '<span class="badge badge-review">REVIEW</span>';

      card.innerHTML = `
        <div class="thumb-box">
          <img src="/api/photos/${it.id}/thumbnail" alt="${escapeHtml(it.filename)}" loading="lazy" />
          <div class="card-check">${sel ? "✓" : ""}</div>
          <div class="card-badges">
            ${recBadge}
            <span class="badge">${Math.round(it.confidence * 100)}%</span>
          </div>
        </div>
        <div class="card-meta">
          <span class="card-filename" title="${escapeHtml(it.filename)}">${escapeHtml(it.filename)}</span>
          <span class="card-stars">${it.rating ? "★".repeat(it.rating) : ""}</span>
        </div>
        <div class="card-reason">${escapeHtml(it.explanation)}</div>
      `;

      card.addEventListener("click", (e) => {
        if (e.ctrlKey || e.metaKey || e.target.closest(".card-check")) {
          if (state.selectedIds.has(it.id)) state.selectedIds.delete(it.id);
          else state.selectedIds.add(it.id);
        } else {
          state.selectedIds.clear();
          state.selectedIds.add(it.id);
        }
        syncSelectionVisuals();
        updateSelectionBar();
        if (!$("inspectorDrawer").hidden) renderInspector(it.id, it);
      });

      card.addEventListener("dblclick", () => {
        if (it.related_photo_ids?.length) {
          openCompare([it.id, ...it.related_photo_ids].slice(0, 4));
        } else {
          const idx = state.photos.findIndex((p) => p.id === it.id);
          if (idx >= 0) openLoupe(idx);
        }
      });

      grid.appendChild(card);
    });
  }

  /* ---------------- Batch Curation & Safe Delete ---------------- */
  async function batchCurate(payload, triggerBtn = null, label = "Saving...") {
    const ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    await withButtonLoading(triggerBtn, label, async () => {
      await api("/api/photos/batch/curation", {
        method: "PATCH",
        body: JSON.stringify({ photo_ids: ids, ...payload }),
      });
      await loadPhotos();
      if (state.activeView === "culling") await loadAICullingOverview();
      showToast(`Updated ${ids.length} photo${ids.length > 1 ? "s" : ""}`, "success");
    });
  }

  function openDeleteModal(idsOverride = null) {
    const ids = idsOverride || Array.from(state.selectedIds);
    if (!ids.length) {
      showToast("Select at least one photo first", "info");
      return;
    }
    const lookup = new Map(state.photos.map((p) => [p.id, p]));
    const matched = ids.map((id) => lookup.get(id)).filter(Boolean);
    const folders = Array.from(new Set(matched.map((p) => p.directory_path).filter(Boolean)));

    $("deleteModal").dataset.targetIds = JSON.stringify(ids);
    $("deleteSummaryText").textContent = `Delete ${ids.length} selected photo${ids.length > 1 ? "s" : ""} from ${folders.length ? folders.join(", ") : "your library"}?`;
    $("deleteFilePreview").innerHTML = matched
      .slice(0, 25)
      .map((p) => `<div>• ${escapeHtml(p.filename)}</div>`)
      .join("") + (matched.length > 25 ? `<div>… and ${matched.length - 25} more</div>` : "");
    $("deleteModal").hidden = false;
  }

  async function confirmDelete() {
    const ids = JSON.parse($("deleteModal").dataset.targetIds || "[]");
    const mode = document.querySelector('input[name="deleteMode"]:checked')?.value || "recycle_bin";
    await withButtonLoading($("btnConfirmDelete"), "Deleting...", async () => {
      await api("/api/photos/remove", {
        method: "POST",
        body: JSON.stringify({ photo_ids: ids, mode }),
      });
      ids.forEach((id) => state.selectedIds.delete(id));
      $("deleteModal").hidden = true;
      $("loupeOverlay").hidden = true;
      await loadPhotos();
      if (state.activeView === "culling") await loadAICullingOverview();
      if (state.activeView === "compare") {
        state.compareItems = state.compareItems.filter((it) => !ids.includes(it.id));
        renderCompareStage();
      }
      const modeMsg =
        mode === "recycle_bin"
          ? "moved to Recycle Bin"
          : mode === "quarantine"
          ? "moved to FrameVault Quarantine"
          : "removed from library";
      showToast(`${ids.length} photo${ids.length > 1 ? "s" : ""} ${modeMsg}`, "success");
    });
  }

  /* ---------------- Pro Side-by-Side Compare ---------------- */
  async function openCompare(photoIds, triggerBtn = null) {
    const ids = (photoIds || []).slice(0, 4);
    if (ids.length < 2) {
      showToast("Select 2 to 4 photos to compare side-by-side", "info");
      return;
    }
    await withButtonLoading(triggerBtn, "Loading...", async () => {
      const data = await api("/api/photos/compare", {
        method: "POST",
        body: JSON.stringify({ photo_ids: ids }),
      });
      state.compareItems = data.items || [];
      state.compareZoom = 1;
      state.comparePan = { x: 0, y: 0 };
      syncCompareZoomBtns();
      setActiveNav($("navCompare"));
      switchView("compare", "Compare Studio");
      renderCompareStage();
    });
  }

  async function loadSimilarBursts(triggerBtn = null) {
    await withButtonLoading(triggerBtn, "Scanning...", async () => {
      const data = await api("/api/curation/duplicates/near");
      const groups = data.groups || [];
      const strip = $("burstStrip");
      strip.innerHTML = "";
      if (!groups.length) {
        showToast("No similar bursts detected in library", "info");
        return;
      }
      groups.slice(0, 8).forEach((g, idx) => {
        const b = document.createElement("button");
        b.className = "btn btn-subtle btn-sm";
        b.textContent = `Burst ${idx + 1} (${g.photos.length})`;
        b.addEventListener("click", () => openCompare(g.photos.map((x) => x.id), b));
        strip.appendChild(b);
      });
      await openCompare(groups[0].photos.map((x) => x.id));
    });
  }

  function applyCompareTransform() {
    document.querySelectorAll(".compare-viewport img").forEach((img) => {
      img.style.transform = `translate(${state.comparePan.x}px, ${state.comparePan.y}px) scale(${state.compareZoom})`;
    });
  }

  function syncCompareZoomBtns() {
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

    let winnerId = state.compareItems[0]?.id;
    let bestScore = -1;
    state.compareItems.forEach((it) => {
      const s = Number(it.sharpness_score || it.technical_score || 0);
      if (s > bestScore) { bestScore = s; winnerId = it.id; }
    });

    state.compareItems.forEach((item) => {
      const isWinner = item.id === winnerId && state.compareItems.length >= 2;
      const pane = document.createElement("div");
      pane.className = `compare-pane${isWinner ? " winner" : ""}`;
      const sharp = item.sharpness_score != null ? Math.round(item.sharpness_score * 100) : "—";
      pane.innerHTML = `
        <div class="compare-pane-head">
          <span class="card-filename" title="${escapeHtml(item.filename)}">${escapeHtml(item.filename)}</span>
          ${isWinner ? '<span class="winner-tag">★ Sharpest</span>' : ""}
        </div>
        <div class="compare-viewport">
          <img src="/api/photos/${item.id}/preview" alt="${escapeHtml(item.filename)}" draggable="false" />
        </div>
        <div class="compare-metrics">
          <span>Sharpness: <strong>${sharp}</strong></span>
          <span>Exposure: <strong>${escapeHtml(item.exposure_status || "Balanced")}</strong></span>
          <span>Status: <strong>${escapeHtml(item.flag)}</strong></span>
        </div>
        <div class="compare-pane-actions">
          <div style="display:flex;gap:6px;">
            <button class="btn btn-subtle btn-sm cmp-pick">✓ Pick</button>
            <button class="btn btn-subtle btn-sm cmp-reject">✕ Reject</button>
          </div>
          <button class="btn btn-danger btn-sm cmp-del">Delete</button>
        </div>
      `;

      const vp = pane.querySelector(".compare-viewport");
      let dragging = false, sx = 0, sy = 0;
      vp.addEventListener("mousedown", (e) => { dragging = true; sx = e.clientX - state.comparePan.x; sy = e.clientY - state.comparePan.y; });
      window.addEventListener("mousemove", (e) => { if (!dragging) return; state.comparePan.x = e.clientX - sx; state.comparePan.y = e.clientY - sy; applyCompareTransform(); });
      window.addEventListener("mouseup", () => { dragging = false; });
      vp.addEventListener("wheel", (e) => {
        e.preventDefault();
        state.compareZoom = Math.min(4, Math.max(1, Number((state.compareZoom + (e.deltaY < 0 ? 0.3 : -0.3)).toFixed(2))));
        if (state.compareZoom === 1) state.comparePan = { x: 0, y: 0 };
        syncCompareZoomBtns();
        applyCompareTransform();
      }, { passive: false });

      pane.querySelector(".cmp-pick").addEventListener("click", async (e) => {
        await withButtonLoading(e.currentTarget, "...", async () => {
          await api(`/api/photos/${item.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "pick" }) });
          item.flag = "pick";
          renderCompareStage();
          await loadPhotos();
        });
      });
      pane.querySelector(".cmp-reject").addEventListener("click", async (e) => {
        await withButtonLoading(e.currentTarget, "...", async () => {
          await api(`/api/photos/${item.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "reject" }) });
          item.flag = "reject";
          renderCompareStage();
          await loadPhotos();
        });
      });
      pane.querySelector(".cmp-del").addEventListener("click", () => openDeleteModal([item.id]));
      stage.appendChild(pane);
    });
    applyCompareTransform();
  }

  /* ---------------- 7-Template Event Auto-Organization ---------------- */
  async function runSmartAnalyze() {
    await withButtonLoading($("btnSmartAnalyze"), "Analyzing event...", async () => {
      const payload = {
        template_id: $("orgTemplateSelect").value || null,
        event_name: $("orgProjectName").value.trim() || null,
        event_date: $("orgProjectDate").value || null,
        location: $("orgProjectLocation").value.trim() || null,
      };
      const data = await api("/api/smart-organize/analyze", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (data.empty) {
        showToast("Import photos first before organizing", "info");
        return;
      }
      state.smartPlan = data;
      $("smartOrgPlan").hidden = false;
      $("smartOrgResult").hidden = true;
      $("detectedEventType").textContent = data.detected_event_type;
      $("detectedConfidence").textContent = `${Math.round((data.confidence || 0.8) * 100)}% confidence`;
      $("detectedReasoning").textContent = data.reasoning || "";
      $("orgEventName").value = data.suggested_event_name || "Organized_Event";
      if (!$("orgTargetRoot").value.trim()) $("orgTargetRoot").value = data.target_root_suggestion || "";

      const unclass = data.unclassified_photo_ids?.length || 0;
      $("unclassifiedBadge").hidden = unclass === 0;
      $("unclassifiedBadge").textContent = `${unclass} unclassified`;

      const cards = $("phaseCards");
      cards.innerHTML = "";
      (data.phases || []).forEach((ph, idx) => {
        const card = document.createElement("div");
        card.className = "phase-card";
        const thumbs = (ph.sample_photo_ids || [])
          .map((pid) => `<img src="/api/photos/${pid}/thumbnail" alt="" loading="lazy" />`)
          .join("");
        card.innerHTML = `
          <input class="phase-name-input" type="text" value="${escapeHtml(ph.folder_name)}" data-idx="${idx}" title="Rename folder before applying" />
          <div class="phase-count">${ph.photo_count} photo${ph.photo_count === 1 ? "" : "s"}</div>
          <div class="phase-thumbs">${thumbs}</div>
        `;
        card.querySelector(".phase-name-input").addEventListener("input", (e) => {
          state.smartPlan.phases[idx].folder_name = e.target.value;
        });
        cards.appendChild(card);
      });
      showToast(`Prepared ${data.detected_event_type} folder plan (${data.phases.length} sections)`, "success");
    });
  }

  async function runSmartExecute() {
    if (!state.smartPlan) return;
    const targetRoot = $("orgTargetRoot").value.trim();
    const eventFolderName = $("orgEventName").value.trim();
    const operation = document.querySelector('input[name="orgOp"]:checked')?.value || "copy";
    const includeRejected = $("orgIncludeRejected").checked;
    const namingTemplate = $("orgNamingPattern").value || "{orig}";
    const location = $("orgProjectLocation").value.trim();

    if (!targetRoot) {
      showToast("Choose a destination directory first", "error");
      return;
    }
    let confirmMove = false;
    if (operation === "move") {
      confirmMove = window.confirm("Move original files into the organized event folders? (Undo is available right after.)");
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
          naming_template: namingTemplate,
          location,
        }),
      });
      state.lastBatchIds = res.batch_ids || [];
      lastOrganizedDir = res.event_dir || "";
      loadWorkflowSummary();
      $("btnSmartRollback").hidden = state.lastBatchIds.length === 0;
      const box = $("smartOrgResult");
      box.hidden = false;
      box.innerHTML = `<strong>Success!</strong> Organized <strong>${res.total_organized}</strong> photos into <code>${escapeHtml(res.event_dir)}</code> (${res.folders.length} folders created).`;
      showToast(`Organized ${res.total_organized} photos into folders`, "success");
    });
  }

  async function runSmartRollback() {
    if (!state.lastBatchIds.length) return;
    await withButtonLoading($("btnSmartRollback"), "Rolling back...", async () => {
      await api("/api/smart-organize/rollback", {
        method: "POST",
        body: JSON.stringify({ batch_ids: state.lastBatchIds }),
      });
      state.lastBatchIds = [];
      $("btnSmartRollback").hidden = true;
      $("smartOrgResult").hidden = true;
      showToast("Folder organization rolled back cleanly", "success");
    });
  }

  /* ---------------- Dedicated Full-Screen Photo Viewer (Loupe) ---------------- */
  function applyLoupeTransform() {
    const img = $("loupeImg");
    img.style.transform = `translate(${state.loupePan.x}px, ${state.loupePan.y}px) scale(${state.loupeZoom}) rotate(${state.loupeRotate}deg)`;
  }

  function openLoupe(idx) {
    const photo = state.photos[idx];
    if (!photo) return;
    state.loupeIndex = idx;
    state.loupeZoom = 1;
    state.loupeRotate = 0;
    state.loupePan = { x: 0, y: 0 };
    $("loupeFilename").textContent = photo.filename;
    $("loupeCounter").textContent = `${idx + 1} / ${state.photos.length}`;
    $("loupeExifSummary").textContent = `${photo.width || "?"}×${photo.height || "?"} · ${photo.flag.toUpperCase()} · ${photo.rating || 0}★`;
    $("loupeImg").src = `/api/photos/${photo.id}/preview`;
    applyLoupeTransform();
    $("loupeOverlay").hidden = false;

    // Render compact filmstrip around current photo
    const strip = $("loupeFilmstrip");
    strip.innerHTML = "";
    const start = Math.max(0, idx - 15);
    const end = Math.min(state.photos.length, idx + 16);
    for (let i = start; i < end; i++) {
      const p = state.photos[i];
      const th = document.createElement("img");
      th.src = `/api/photos/${p.id}/thumbnail`;
      th.alt = p.filename;
      if (i === idx) th.classList.add("active");
      th.addEventListener("click", () => openLoupe(i));
      strip.appendChild(th);
    }
  }

  function stepLoupe(delta) {
    if ($("loupeOverlay").hidden || !state.photos.length) return;
    openLoupe((state.loupeIndex + delta + state.photos.length) % state.photos.length);
  }

  /* ---------------- Directory Browser & Import ---------------- */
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
      showToast("Choose a photo folder first", "error");
      return;
    }
    const recursive = $("importRecursive").checked;
    const runAI = $("importRunAIAfter").checked;

    await withButtonLoading($("btnStartImport"), "Scanning...", async () => {
      const job = await api("/api/scan/folder", {
        method: "POST",
        body: JSON.stringify({ folder_path: sourcePath, recursive, async_thumbnails: true }),
      });
      const jobId = job.id;
      $("importModal").hidden = true;
      const pill = $("scanStatusPill");
      if (pill) { pill.hidden = false; pill.textContent = "Instant scanning…"; }

      let finalJob = job;
      let loadedOnce = false;
      for (let i = 0; i < 240; i++) {
        await new Promise((r) => setTimeout(r, 300));
        const polled = await api(`/api/scan/jobs/${jobId}`);
        finalJob = polled;
        if (pill) {
          pill.textContent = polled.status === "indexing_thumbnails"
            ? `Thumbnails ${polled.thumbnails_done}/${polled.thumbnails_pending} (browse ready)`
            : `Scanning ${polled.indexed_files}/${polled.total_discovered || "?"}…`;
        }
        if (!loadedOnce && (polled.indexed_files > 0 || polled.status === "indexing_thumbnails")) {
          loadedOnce = true;
          await loadPhotos();
          await loadWorkflowSummary();
        }
        if (polled.status === "completed") break;
        if (polled.status === "failed") throw new Error(polled.error_message || "Instant scan failed");
      }
      if (pill) pill.hidden = true;
      await loadPhotos();
      await loadWorkflowSummary();
      showToast(
        `Instant scan complete: +${finalJob.added_files || 0} added, ${finalJob.renamed_files || 0} renamed, ${finalJob.unchanged_files || 0} unchanged`,
        "success"
      );
      if (runAI) {
        setActiveNav($("navCulling"));
        switchView("culling", "AI Culling");
        await runAICullingAnalysis();
      }
    });
  }

  /* ---------------- Wire All Events Cleanly ---------------- */
  function bindEvents() {
    // Theme toggle
    $("btnToggleTheme").addEventListener("click", () => {
      const html = document.documentElement;
      const next = html.dataset.theme === "dark" ? "light" : "dark";
      html.dataset.theme = next;
      localStorage.setItem("fv_theme", next);
    });
    const savedTheme = localStorage.getItem("fv_theme");
    if (savedTheme === "light" || savedTheme === "dark") document.documentElement.dataset.theme = savedTheme;

    // Sidebar & Inspector toggles
    $("btnToggleSidebar").addEventListener("click", () => { $("leftSidebar").hidden = !$("leftSidebar").hidden; });
    $("btnToggleInspector").addEventListener("click", () => {
      const d = $("inspectorDrawer");
      d.hidden = !d.hidden;
      $("btnToggleInspector").classList.toggle("active", !d.hidden);
      if (!d.hidden) {
        const fid = Array.from(state.selectedIds)[0] || state.photos[0]?.id;
        renderInspector(fid);
      }
    });
    $("btnCloseInspector").addEventListener("click", () => {
      $("inspectorDrawer").hidden = true;
      $("btnToggleInspector").classList.remove("active");
    });

    // Primary Sidebar Nav items
    $("navAllPhotos").addEventListener("click", (e) => {
      state.libraryFilter = "all"; state.activeFolder = null; state.activeCollectionId = null;
      setActiveNav(e.currentTarget); switchView("library", "All Photos"); loadPhotos();
    });
    $("navRecent").addEventListener("click", (e) => {
      state.libraryFilter = "recent"; state.activeFolder = null; state.activeCollectionId = null;
      setActiveNav(e.currentTarget); switchView("library", "Recently Added"); loadPhotos();
    });
    $("navPicks").addEventListener("click", (e) => {
      state.libraryFilter = "pick"; state.activeFolder = null; state.activeCollectionId = null;
      setActiveNav(e.currentTarget); switchView("library", "Picks"); loadPhotos();
    });
    $("navRejected").addEventListener("click", (e) => {
      state.libraryFilter = "reject"; state.activeFolder = null; state.activeCollectionId = null;
      setActiveNav(e.currentTarget); switchView("library", "Rejected"); loadPhotos();
    });
    $("navCulling").addEventListener("click", (e) => { setActiveNav(e.currentTarget); switchView("culling", "AI Culling"); });
    $("navCompare").addEventListener("click", (e) => { setActiveNav(e.currentTarget); switchView("compare", "Compare Studio"); });
    $("navOrganize").addEventListener("click", (e) => { setActiveNav(e.currentTarget); switchView("organize", "Events & Auto-Organize"); });

    // New Virtual Collection
    $("btnNewCollection").addEventListener("click", async () => {
      const name = window.prompt("New virtual collection name:");
      if (!name || !name.trim()) return;
      try {
        const col = await api("/api/collections", { method: "POST", body: JSON.stringify({ name: name.trim() }) });
        if (state.selectedIds.size > 0 && col?.id) {
          await api(`/api/collections/${col.id}/photos`, {
            method: "POST",
            body: JSON.stringify({ photo_ids: Array.from(state.selectedIds) }),
          });
        }
        await loadSidebarMetadata();
        showToast(`Created collection "${name.trim()}"`, "success");
      } catch (err) {
        showToast(err?.message || "Failed to create collection", "error");
      }
    });

    // Search & Library Filters
    let searchTimer = null;
    $("searchInput").addEventListener("input", (e) => {
      state.search = e.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadPhotos(), 200);
    });
    $("formatFilter").addEventListener("change", (e) => { state.formatFilter = e.target.value; loadPhotos(); });
    $("ratingFilter").addEventListener("change", (e) => { state.minRating = Number(e.target.value); loadPhotos(); });
    $("sortSelect").addEventListener("change", (e) => { state.sort = e.target.value; loadPhotos(); });
    $("groupByDateToggle").addEventListener("change", (e) => { state.groupByDate = e.target.checked; renderGrid(); });
    $("thumbSizeSlider").addEventListener("input", (e) => { $("photoGrid").style.setProperty("--thumb-size", `${e.target.value}px`); });

    $("btnModeGrid").addEventListener("click", () => {
      state.viewMode = "grid";
      $("btnModeGrid").classList.add("active");
      $("btnModeFilmstrip").classList.remove("active");
      renderGrid();
    });
    $("btnModeFilmstrip").addEventListener("click", () => {
      state.viewMode = "filmstrip";
      $("btnModeFilmstrip").classList.add("active");
      $("btnModeGrid").classList.remove("active");
      renderGrid();
    });
    $("btnFilmstripOpenLoupe").addEventListener("click", () => {
      const fid = Array.from(state.selectedIds)[0];
      const idx = Math.max(0, state.photos.findIndex((p) => p.id === fid));
      openLoupe(idx);
    });

    $("btnSelectAll").addEventListener("click", () => {
      state.photos.forEach((p) => state.selectedIds.add(p.id));
      syncSelectionVisuals(); updateSelectionBar();
    });
    $("btnSelectRejected").addEventListener("click", () => {
      state.selectedIds.clear();
      state.photos.filter((p) => p.flag === "reject").forEach((p) => state.selectedIds.add(p.id));
      syncSelectionVisuals(); updateSelectionBar();
      if (!state.selectedIds.size) showToast("No rejected photos in current view", "info");
    });

    // Floating Selection Bar
    $("btnSelPick").addEventListener("click", () => batchCurate({ flag: "pick" }, $("btnSelPick"), "Picking..."));
    $("btnSelReject").addEventListener("click", () => batchCurate({ flag: "reject" }, $("btnSelReject"), "Rejecting..."));
    $("btnSelUnflag").addEventListener("click", () => batchCurate({ flag: "unflagged" }, $("btnSelUnflag"), "Clearing..."));
    document.querySelectorAll("#selStars button").forEach((b) => b.addEventListener("click", () => batchCurate({ rating: Number(b.dataset.star) })));
    document.querySelectorAll("#selColors button").forEach((b) => b.addEventListener("click", () => batchCurate({ color_label: b.dataset.color })));
    $("btnSelCompare").addEventListener("click", () => openCompare(Array.from(state.selectedIds), $("btnSelCompare")));
    $("btnSelDelete").addEventListener("click", () => openDeleteModal());
    $("btnSelClear").addEventListener("click", () => { state.selectedIds.clear(); syncSelectionVisuals(); updateSelectionBar(); });

    // AI Culling Controls
    $("btnRunAICulling").addEventListener("click", runAICullingAnalysis);
    $("btnCullSelectCategory").addEventListener("click", () => {
      const cat = state.cullingData?.categories?.find((c) => c.id === state.activeCullCat);
      if (!cat?.photo_ids?.length) return;
      state.selectedIds.clear();
      cat.photo_ids.forEach((id) => state.selectedIds.add(id));
      syncSelectionVisuals(); updateSelectionBar();
    });
    $("btnCullKeepRecommended").addEventListener("click", async () => {
      const cat = state.cullingData?.categories?.find((c) => c.id === "recommended_picks");
      if (!cat?.photo_ids?.length) { showToast("No recommended picks yet — run AI Culling first", "info"); return; }
      await withButtonLoading($("btnCullKeepRecommended"), "Picking...", async () => {
        await api("/api/photos/batch/curation", { method: "PATCH", body: JSON.stringify({ photo_ids: cat.photo_ids, flag: "pick" }) });
        await loadPhotos(); await loadAICullingOverview();
        showToast(`Marked ${cat.photo_ids.length} recommended photos as Pick`, "success");
      });
    });
    $("btnCullRejectCategory").addEventListener("click", async () => {
      const cat = state.cullingData?.categories?.find((c) => c.id === state.activeCullCat);
      if (!cat?.photo_ids?.length) return;
      await withButtonLoading($("btnCullRejectCategory"), "Rejecting...", async () => {
        await api("/api/photos/batch/curation", { method: "PATCH", body: JSON.stringify({ photo_ids: cat.photo_ids, flag: "reject" }) });
        await loadPhotos(); await loadAICullingOverview();
        showToast(`Marked ${cat.photo_ids.length} photos in "${cat.label}" as Rejected`, "success");
      });
    });
    $("btnCullDeleteRejected").addEventListener("click", () => {
      const rejectedIds = state.photos.filter((p) => p.flag === "reject").map((p) => p.id);
      if (!rejectedIds.length) { showToast("No rejected photos to delete", "info"); return; }
      openDeleteModal(rejectedIds);
    });

    // Compare Controls
    $("btnLoadBursts").addEventListener("click", () => loadSimilarBursts($("btnLoadBursts")));
    $("btnCompareAutoBursts").addEventListener("click", () => loadSimilarBursts($("btnCompareAutoBursts")));
    document.querySelectorAll(".zoom-preset").forEach((b) => {
      b.addEventListener("click", () => {
        state.compareZoom = Number(b.dataset.zoom);
        if (state.compareZoom === 1) state.comparePan = { x: 0, y: 0 };
        syncCompareZoomBtns(); applyCompareTransform();
      });
    });
    $("btnCompareResetPan").addEventListener("click", () => {
      state.compareZoom = 1; state.comparePan = { x: 0, y: 0 }; syncCompareZoomBtns(); applyCompareTransform();
    });

    // Event Auto-Organize Controls
    $("btnSmartAnalyze").addEventListener("click", runSmartAnalyze);
    $("btnSmartExecute").addEventListener("click", runSmartExecute);
    $("btnSmartRollback").addEventListener("click", runSmartRollback);
    $("btnBrowseOrgTarget").addEventListener("click", () => {
      withButtonLoading($("btnBrowseOrgTarget"), "Opening...", async () => {
        const picked = await pickFolderNativeFirst("Choose Destination Root Folder", $("orgTargetRoot").value.trim(), "target");
        if (picked) $("orgTargetRoot").value = picked;
      });
    });
    $("btnCloseTargetBrowser").addEventListener("click", () => { $("targetBrowserModal").hidden = true; });
    $("btnCancelTargetBrowser").addEventListener("click", () => { $("targetBrowserModal").hidden = true; });
    $("btnTargetUp").addEventListener("click", () => browseDirectory(state.targetParent, "target"));
    $("btnSelectTargetFolder").addEventListener("click", () => {
      if (state.targetCurrentPath) $("orgTargetRoot").value = state.targetCurrentPath;
      $("targetBrowserModal").hidden = true;
    });

    // Import Modal + Native Windows Explorer Picker
    const openImport = () => { $("importModal").hidden = false; };
    $("btnOpenImport").addEventListener("click", openImport);
    $("btnEmptyImport").addEventListener("click", async () => {
      const picked = await pickFolderNativeFirst("Select Photo Folder to Import", null, null);
      if (picked) {
        $("importPathInput").value = picked;
        $("importModal").hidden = false;
      } else {
        $("importModal").hidden = false;
      }
    });
    $("btnNativePickFolder").addEventListener("click", () => {
      withButtonLoading($("btnNativePickFolder"), "Opening Explorer...", async () => {
        const picked = await pickFolderNativeFirst("Select Photo Folder to Import", $("importPathInput").value.trim(), "import");
        if (picked) {
          $("importPathInput").value = picked;
          showToast(`Selected folder: ${picked}`, "success");
        }
      });
    });
    $("btnBrowseImport").addEventListener("click", () => browseDirectory($("importPathInput").value.trim() || null, "import"));
    $("btnImportUp").addEventListener("click", () => browseDirectory(state.importParent, "import"));
    $("btnCloseImport").addEventListener("click", () => { $("importModal").hidden = true; });
    $("btnCancelImport").addEventListener("click", () => { $("importModal").hidden = true; });
    $("btnStartImport").addEventListener("click", startImport);

    // Drag & Drop hint on Import dropzone
    const dz = $("importDropzone");
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.style.borderColor = "var(--accent)"; });
    dz.addEventListener("dragleave", () => { dz.style.borderColor = ""; });
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.style.borderColor = "";
      const f = e.dataTransfer?.files?.[0];
      if (f && f.path) {
        $("importPathInput").value = f.path;
        showToast(`Dropped path: ${f.path}`, "success");
      } else {
        showToast("Use 'Choose Folder (Windows Explorer)' to grant full folder path access", "info");
      }
    });

    // Delete Modal
    $("btnCloseDelete").addEventListener("click", () => { $("deleteModal").hidden = true; });
    $("btnCancelDelete").addEventListener("click", () => { $("deleteModal").hidden = true; });
    $("btnConfirmDelete").addEventListener("click", confirmDelete);

    // Dedicated Full-Screen Loupe Viewer Controls
    $("btnCloseLoupe").addEventListener("click", () => { $("loupeOverlay").hidden = true; });
    $("btnLoupePrev").addEventListener("click", () => stepLoupe(-1));
    $("btnLoupeNext").addEventListener("click", () => stepLoupe(1));
    $("btnLoupeZoomIn").addEventListener("click", () => { state.loupeZoom = Math.min(4, state.loupeZoom + 0.5); applyLoupeTransform(); });
    $("btnLoupeZoomOut").addEventListener("click", () => { state.loupeZoom = Math.max(1, state.loupeZoom - 0.5); if (state.loupeZoom === 1) state.loupePan = { x: 0, y: 0 }; applyLoupeTransform(); });
    $("btnLoupeFit").addEventListener("click", () => { state.loupeZoom = 1; state.loupePan = { x: 0, y: 0 }; applyLoupeTransform(); });
    $("btnLoupe100").addEventListener("click", () => { state.loupeZoom = 2; applyLoupeTransform(); });
    $("btnLoupeRotate").addEventListener("click", () => { state.loupeRotate = (state.loupeRotate + 90) % 360; applyLoupeTransform(); });
    $("btnLoupeFullscreen").addEventListener("click", () => {
      if (!document.fullscreenElement) $("loupeOverlay").requestFullscreen?.().catch(() => {});
      else document.exitFullscreen?.().catch(() => {});
    });
    $("btnLoupePick").addEventListener("click", async () => {
      const p = state.photos[state.loupeIndex];
      if (!p) return;
      await withButtonLoading($("btnLoupePick"), "...", async () => {
        await api(`/api/photos/${p.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "pick" }) });
        await loadPhotos(); openLoupe(state.loupeIndex);
      });
    });
    $("btnLoupeReject").addEventListener("click", async () => {
      const p = state.photos[state.loupeIndex];
      if (!p) return;
      await withButtonLoading($("btnLoupeReject"), "...", async () => {
        await api(`/api/photos/${p.id}/curation`, { method: "PATCH", body: JSON.stringify({ flag: "reject" }) });
        await loadPhotos(); openLoupe(state.loupeIndex);
      });
    });
    $("btnLoupeDelete").addEventListener("click", () => {
      const p = state.photos[state.loupeIndex];
      if (p) openDeleteModal([p.id]);
    });

    // Loupe Pan & Wheel Zoom
    const lc = $("loupeCanvas");
    let lDrag = false, lsx = 0, lsy = 0;
    lc.addEventListener("mousedown", (e) => { if (state.loupeZoom <= 1) return; lDrag = true; lsx = e.clientX - state.loupePan.x; lsy = e.clientY - state.loupePan.y; });
    window.addEventListener("mousemove", (e) => { if (!lDrag) return; state.loupePan.x = e.clientX - lsx; state.loupePan.y = e.clientY - lsy; applyLoupeTransform(); });
    window.addEventListener("mouseup", () => { lDrag = false; });
    lc.addEventListener("wheel", (e) => {
      e.preventDefault();
      state.loupeZoom = Math.min(4, Math.max(1, Number((state.loupeZoom + (e.deltaY < 0 ? 0.25 : -0.25)).toFixed(2))));
      if (state.loupeZoom === 1) state.loupePan = { x: 0, y: 0 };
      applyLoupeTransform();
    }, { passive: false });

    // Keyboard Shortcuts
    document.addEventListener("keydown", (e) => {
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if (e.key === "Escape") {
        $("loupeOverlay").hidden = true; $("importModal").hidden = true;
        $("deleteModal").hidden = true; $("targetBrowserModal").hidden = true;
        return;
      }
      if (!$("loupeOverlay").hidden) {
        if (e.key === "ArrowRight") stepLoupe(1);
        else if (e.key === "ArrowLeft") stepLoupe(-1);
        else if (e.key.toLowerCase() === "p") $("btnLoupePick").click();
        else if (e.key.toLowerCase() === "x") $("btnLoupeReject").click();
        else if (e.key === "+" || e.key === "=") $("btnLoupeZoomIn").click();
        else if (e.key === "-") $("btnLoupeZoomOut").click();
        return;
      }
      if (e.key === " " && state.activeView === "library" && state.photos.length) {
        e.preventDefault();
        const fid = Array.from(state.selectedIds)[0];
        const idx = Math.max(0, state.photos.findIndex((p) => p.id === fid));
        openLoupe(idx);
        return;
      }
      if (state.selectedIds.size > 0) {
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


  /* ---------------- v4.0 Unified Workflow, Lightroom, Convert & Drive ---------------- */
  let lastOrganizedDir = "";
  let convertPresetsMap = {};

  async function loadWorkflowSummary() {
    try {
      const data = await api("/api/workflow/summary");
      const st = data.stages || {};
      $("pipeCntSource").textContent = String(st.source ?? 0);
      $("pipeCntCurated").textContent = String(st.curated ?? 0);
      $("pipeCntOrganized").textContent = String(st.organized ?? 0);
      $("pipeCntEdited").textContent = String(st.edited ?? 0);
      $("pipeCntUploaded").textContent = String(st.uploaded ?? 0);
      $("cntDriveStatus").textContent = data.drive_connected ? "On" : "Off";
      $("cntDriveStatus").classList.toggle("good", Boolean(data.drive_connected));
    } catch {
      // non-fatal
    }
  }

  async function loadLightroomConfig() {
    try {
      const cfg = await api("/api/lightroom/config");
      $("lrExePath").value = cfg.preferred_path || "";
      $("lrAppType").value = cfg.preferred_type || "classic";
      $("lrWorkflowNote").textContent = cfg.catalog_workflow_note || "";
      const box = $("lrDetectedList");
      box.innerHTML = "";
      (cfg.detected_apps || []).forEach((app) => {
        const b = document.createElement("button");
        b.className = "btn btn-subtle btn-sm";
        b.textContent = `Use ${app.name}`;
        b.addEventListener("click", () => {
          $("lrExePath").value = app.path;
          $("lrAppType").value = app.type;
        });
        box.appendChild(b);
      });
    } catch {
      // ignore
    }
  }

  async function openInLightroom(photoIds = null, scope = "selected", triggerBtn = null) {
    await withButtonLoading(triggerBtn, "Opening Lr...", async () => {
      const res = await api("/api/lightroom/open-photos", {
        method: "POST",
        body: JSON.stringify({ photo_ids: photoIds, scope }),
      });
      const box = $("lrActionResult");
      if (box) {
        box.hidden = false;
        box.innerHTML = `<strong>${res.launched ? "Opened in Lightroom" : "Lightroom Ready"}:</strong> ${res.file_count} original file(s) prepared. ${escapeHtml(res.catalog_workflow_note || "")}`;
      }
      showToast(
        res.launched ? `Opened ${res.file_count} photo(s) in Adobe Lightroom` : `Prepared ${res.file_count} original path(s) for Lightroom`,
        "success"
      );
    });
  }

  async function openInExplorer(targetPath, selectFile = false, triggerBtn = null) {
    if (!targetPath) {
      showToast("No folder path available yet", "info");
      return;
    }
    await withButtonLoading(triggerBtn, "Opening...", async () => {
      await api("/api/explorer/open", {
        method: "POST",
        body: JSON.stringify({ target_path: targetPath, select_file: selectFile }),
      });
      showToast("Opened in Windows Explorer", "success");
    });
  }

  async function loadConvertPresets() {
    try {
      const data = await api("/api/convert/presets");
      convertPresetsMap = {};
      (data.presets || []).forEach((pr) => { convertPresetsMap[pr.id] = pr; });
    } catch {
      // ignore
    }
  }

  function getConvertPayload() {
    const scope = $("convScope").value;
    return {
      output_dir: $("convOutputDir").value.trim(),
      preset_id: $("convPreset").value,
      scope,
      photo_ids: scope === "selected" ? Array.from(state.selectedIds) : null,
      quality: Number($("convQuality").value),
      color_space: $("convColorSpace").value,
      resize_mode: $("convResizeMode").value,
      resize_px: Number($("convResizePx").value || 0),
      preserve_metadata: $("convPreserveMeta").checked,
      skip_existing: $("convSkipExisting").checked,
      filename_pattern: $("convPattern").value.trim() || "{orig}",
      run_async: true,
    };
  }

  async function loadDriveStatus() {
    try {
      const st = await api("/api/drive/status");
      $("driveAccountLabel").textContent = st.connected ? (st.account_email || "Connected Google Account") : "Not connected";
      $("driveBadge").textContent = st.connected ? "Connected" : "Disconnected";
      $("btnDriveDisconnect").hidden = !st.connected;
      $("cntDriveStatus").textContent = st.connected ? "On" : "Off";
    } catch {
      // ignore
    }
  }

  function bindV4Events() {
    // Pipeline bar quick navigation
    $("pipeSource").addEventListener("click", () => $("navAllPhotos").click());
    $("pipeCurated").addEventListener("click", () => $("navPicks").click());
    $("pipeOrganized").addEventListener("click", () => $("navOrganize").click());
    $("pipeEdited").addEventListener("click", () => $("navConvert").click());
    $("pipeUploaded").addEventListener("click", () => $("navDrive").click());

    // Delivery Sidebar Navigation
    $("navLightroom").addEventListener("click", (e) => {
      setActiveNav(e.currentTarget); switchView("lightroom", "Lightroom & Explorer"); loadLightroomConfig();
    });
    $("navConvert").addEventListener("click", (e) => {
      setActiveNav(e.currentTarget); switchView("convert", "RAW → JPEG Export"); loadConvertPresets();
    });
    $("navDrive").addEventListener("click", (e) => {
      setActiveNav(e.currentTarget); switchView("drive", "Google Drive Delivery"); loadDriveStatus();
    });

    // Selection Bar & Loupe Lightroom/Explorer buttons
    $("btnSelLightroom").addEventListener("click", () => openInLightroom(Array.from(state.selectedIds), "selected", $("btnSelLightroom")));
    $("btnSelExplorer").addEventListener("click", () => {
      const fid = Array.from(state.selectedIds)[0];
      const p = state.photos.find((x) => x.id === fid);
      if (p) openInExplorer(p.original_path, true, $("btnSelExplorer"));
    });
    $("btnLoupeLightroom").addEventListener("click", () => {
      const p = state.photos[state.loupeIndex];
      if (p) openInLightroom([p.id], "selected", $("btnLoupeLightroom"));
    });

    // Lightroom View controls
    $("btnLrRefresh").addEventListener("click", () => withButtonLoading($("btnLrRefresh"), "Detecting...", loadLightroomConfig));
    $("btnSaveLrConfig").addEventListener("click", () => withButtonLoading($("btnSaveLrConfig"), "Saving...", async () => {
      await api("/api/lightroom/config", {
        method: "POST",
        body: JSON.stringify({ preferred_path: $("lrExePath").value.trim(), preferred_type: $("lrAppType").value }),
      });
      await loadLightroomConfig();
      await loadWorkflowSummary();
      showToast("Saved Adobe Lightroom configuration", "success");
    }));
    $("btnLrOpenSelected").addEventListener("click", () => openInLightroom(Array.from(state.selectedIds), "selected", $("btnLrOpenSelected")));
    $("btnLrOpenPicked").addEventListener("click", () => openInLightroom(null, "picked", $("btnLrOpenPicked")));
    $("btnLrOpenSourceFolder").addEventListener("click", () => {
      const folder = state.activeFolder || state.photos[0]?.directory_path || "";
      openInExplorer(folder, false, $("btnLrOpenSourceFolder"));
    });
    $("btnLrOpenOrganizedFolder").addEventListener("click", () => {
      openInExplorer(lastOrganizedDir || $("orgTargetRoot").value.trim(), false, $("btnLrOpenOrganizedFolder"));
    });

    // RAW -> JPEG Conversion controls
    $("convQuality").addEventListener("input", (e) => { $("convQualityVal").textContent = String(e.target.value); });
    $("convPreset").addEventListener("change", (e) => {
      const pr = convertPresetsMap[e.target.value];
      if (!pr) return;
      $("convQuality").value = String(pr.quality);
      $("convQualityVal").textContent = String(pr.quality);
      $("convColorSpace").value = pr.color_space;
      $("convResizeMode").value = pr.resize_mode;
      $("convResizePx").value = String(pr.resize_px || 0);
      $("convPreserveMeta").checked = Boolean(pr.preserve_metadata);
      $("convPattern").value = pr.filename_pattern || "{orig}";
    });
    $("btnBrowseConvOut").addEventListener("click", () => withButtonLoading($("btnBrowseConvOut"), "Opening...", async () => {
      const picked = await pickFolderNativeFirst("Choose JPEG Export Folder", $("convOutputDir").value.trim(), "target");
      if (picked) $("convOutputDir").value = picked;
    }));
    $("btnConvPreview").addEventListener("click", () => withButtonLoading($("btnConvPreview"), "Previewing...", async () => {
      const payload = getConvertPayload();
      if (!payload.output_dir) { showToast("Choose an output folder first", "error"); return; }
      const plan = await api("/api/convert/preview", { method: "POST", body: JSON.stringify(payload) });
      const box = $("convPreviewBox");
      box.hidden = false;
      box.innerHTML = `<strong>Direct LibRaw Plan:</strong> ${plan.total_eligible} photo(s) eligible (${plan.raw_count} RAW), ${plan.will_skip_existing} existing skipped → <code>${escapeHtml(plan.output_dir)}</code>.`;
    }));
    $("btnConvStart").addEventListener("click", () => withButtonLoading($("btnConvStart"), "Exporting...", async () => {
      const payload = getConvertPayload();
      if (!payload.output_dir) { showToast("Choose an output folder first", "error"); return; }
      const job = await api("/api/convert/start", { method: "POST", body: JSON.stringify(payload) });
      $("convProgressBox").hidden = false;
      let polled = job;
      for (let i = 0; i < 600; i++) {
        await new Promise((r) => setTimeout(r, 300));
        polled = await api(`/api/convert/jobs/${job.id}`);
        const done = (polled.completed_files || 0) + (polled.skipped_files || 0) + (polled.failed_files || 0);
        const pct = polled.total_files ? Math.round((done / polled.total_files) * 100) : 100;
        $("convProgBar").style.width = `${pct}%`;
        $("convProgStats").textContent = `${polled.completed_files} converted · ${polled.skipped_files} skipped · ${polled.failed_files} failed`;
        if (polled.status === "completed" || polled.status === "failed") break;
      }
      $("convProgTitle").textContent = polled.status === "completed" ? "Batch Conversion Complete" : "Conversion Failed";
      await loadWorkflowSummary();
      showToast(`Converted ${polled.completed_files || 0} JPEG(s)`, "success");
    }));

    // Google Drive Delivery controls
    $("driveSourceMode").addEventListener("change", (e) => {
      $("driveLocalDirField").hidden = e.target.value !== "local_dir";
    });
    $("btnBrowseDriveLocal").addEventListener("click", () => withButtonLoading($("btnBrowseDriveLocal"), "Opening...", async () => {
      const picked = await pickFolderNativeFirst("Choose Local Folder to Upload", $("driveLocalDir").value.trim(), "target");
      if (picked) $("driveLocalDir").value = picked;
    }));
    $("btnSaveDriveClient").addEventListener("click", () => withButtonLoading($("btnSaveDriveClient"), "Saving...", async () => {
      await api("/api/drive/config", {
        method: "POST",
        body: JSON.stringify({ client_id: $("driveClientId").value.trim(), client_secret: $("driveClientSecret").value.trim() }),
      });
      await loadDriveStatus();
      showToast("Saved Google OAuth 2.0 Client settings", "success");
    }));
    $("btnDriveConnect").addEventListener("click", () => withButtonLoading($("btnDriveConnect"), "Connecting...", async () => {
      const res = await api("/api/drive/oauth/start", { method: "POST", body: JSON.stringify({}) });
      if (res.auth_url) {
        window.open(res.auth_url, "_blank", "noopener");
        showToast("Complete Google sign-in in the browser window", "info");
      }
    }));
    $("btnDriveDisconnect").addEventListener("click", () => withButtonLoading($("btnDriveDisconnect"), "Disconnecting...", async () => {
      await api("/api/drive/disconnect", { method: "POST" });
      await loadDriveStatus();
      await loadWorkflowSummary();
      showToast("Disconnected Google Drive account", "info");
    }));
    $("btnDriveBrowseFolders").addEventListener("click", () => withButtonLoading($("btnDriveBrowseFolders"), "Loading...", async () => {
      const data = await api(`/api/drive/folders?parent_id=${encodeURIComponent($("driveParentId").value.trim() || "root")}`);
      const list = $("driveFolderPickerList");
      list.hidden = false;
      list.innerHTML = "";
      (data.folders || []).forEach((f) => {
        const b = document.createElement("button");
        b.className = "btn btn-subtle btn-sm";
        b.textContent = `📁 ${f.name}`;
        b.addEventListener("click", () => { $("driveParentId").value = f.id; showToast(`Selected Drive folder: ${f.name}`, "info"); });
        list.appendChild(b);
      });
      if (!(data.folders || []).length) list.innerHTML = '<span class="muted">No subfolders found in this Drive folder.</span>';
    }));
    $("btnDriveStartUpload").addEventListener("click", () => withButtonLoading($("btnDriveStartUpload"), "Uploading...", async () => {
      const mode = $("driveSourceMode").value;
      const body = {
        parent_folder_id: $("driveParentId").value.trim() || "root",
        project_folder_name: $("driveProjectName").value.trim() || "FrameVault_Delivery",
        include_raw: $("driveIncludeRaw").checked,
        photo_ids: mode === "selected" ? Array.from(state.selectedIds) : null,
        local_dir: mode === "local_dir" ? $("driveLocalDir").value.trim() : null,
        run_async: true,
      };
      const job = await api("/api/drive/upload", { method: "POST", body: JSON.stringify(body) });
      $("driveProgressBox").hidden = false;
      let polled = job;
      for (let i = 0; i < 600; i++) {
        await new Promise((r) => setTimeout(r, 350));
        polled = await api(`/api/drive/jobs/${job.id}`);
        const done = (polled.completed_files || 0) + (polled.skipped_files || 0) + (polled.failed_files || 0);
        const pct = polled.total_files ? Math.round((done / polled.total_files) * 100) : 100;
        const mbps = ((polled.speed_bps || 0) / (1024 * 1024)).toFixed(2);
        $("driveProgBar").style.width = `${pct}%`;
        $("driveProgStats").textContent = `${polled.completed_files}/${polled.total_files} uploaded · ${polled.skipped_files} skipped · ${mbps} MB/s · ETA ${polled.eta_seconds ?? 0}s`;
        if (polled.status === "completed" || polled.status === "failed") break;
      }
      await loadWorkflowSummary();
      const banner = $("driveResultBanner");
      banner.hidden = false;
      if (polled.share_link) {
        banner.innerHTML = `<strong>Upload Complete:</strong> ${polled.completed_files} uploaded, ${polled.skipped_files} skipped. Shareable Drive Folder: <a href="${escapeHtml(polled.share_link)}" target="_blank" rel="noopener">${escapeHtml(polled.share_link)}</a>`;
      } else {
        banner.textContent = `Upload finished: ${polled.completed_files} uploaded, ${polled.failed_files} failed.`;
      }
    }));

    // Keyboard shortcuts for Lightroom (L / Shift+L) and Explorer (E)
    document.addEventListener("keydown", (e) => {
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if (e.key === "L" && e.shiftKey) {
        openInLightroom(null, "picked");
      } else if (e.key.toLowerCase() === "l" && state.selectedIds.size > 0) {
        openInLightroom(Array.from(state.selectedIds), "selected");
      } else if (e.key.toLowerCase() === "e" && state.selectedIds.size > 0) {
        const fid = Array.from(state.selectedIds)[0];
        const p = state.photos.find((x) => x.id === fid);
        if (p) openInExplorer(p.original_path, true);
      }
    });
  }


  /* ---------------- v4.1 Custom AI Folder Organizer ---------------- */
  let customTree = [
    { id: "cf_1", name: "01_Portraits", description: "Close-up portraits, faces, and individual subjects", children: [] },
    { id: "cf_2", name: "02_Crowd_and_Group", description: "Group photos, audience, and people interacting", children: [] },
    { id: "cf_3", name: "03_Venue_and_Details", description: "Wide venue shots, architecture, decorations, and close-up details", children: [] },
  ];
  let customTemplates = [];
  let customPreviewData = null;
  let customLastBatchId = "";
  let draggedFolderId = null;
  let draggedPhotoId = null;

  function genNodeId() {
    return "cf_" + Math.random().toString(36).slice(2, 9);
  }

  function findNodeContext(nodes, targetId, parentArr = nodes) {
    for (let i = 0; i < nodes.length; i++) {
      if (nodes[i].id === targetId) return { node: nodes[i], list: nodes, index: i };
      if (nodes[i].children?.length) {
        const res = findNodeContext(nodes[i].children, targetId, nodes[i].children);
        if (res) return res;
      }
    }
    return null;
  }

  function containsNodeId(node, targetId) {
    if (node.id === targetId) return true;
    return (node.children || []).some((ch) => containsNodeId(ch, targetId));
  }

  function moveFolderNode(sourceId, targetFolderId) {
    if (!sourceId || sourceId === targetFolderId) return;
    const srcCtx = findNodeContext(customTree, sourceId);
    if (!srcCtx) return;
    if (targetFolderId && containsNodeId(srcCtx.node, targetFolderId)) return; // prevent nesting into own descendant

    const [moved] = srcCtx.list.splice(srcCtx.index, 1);
    if (!targetFolderId) {
      customTree.push(moved);
    } else {
      const dstCtx = findNodeContext(customTree, targetFolderId);
      if (dstCtx) {
        dstCtx.node.children = dstCtx.node.children || [];
        dstCtx.node.children.push(moved);
      } else {
        customTree.push(moved);
      }
    }
    renderCustomTree();
  }

  function renderCustomTree() {
    const container = $("customTreeContainer");
    if (!container) return;
    container.innerHTML = "";

    function buildNodes(nodes, parentEl) {
      nodes.forEach((node, idx) => {
        const wrap = document.createElement("div");
        wrap.className = "tree-node-wrap";

        const card = document.createElement("div");
        card.className = "tree-node-card";
        card.draggable = true;
        card.dataset.nodeId = node.id;

        card.addEventListener("dragstart", (e) => {
          e.stopPropagation();
          draggedFolderId = node.id;
          e.dataTransfer.effectAllowed = "move";
        });
        card.addEventListener("dragover", (e) => {
          if (!draggedFolderId || draggedFolderId === node.id) return;
          e.preventDefault();
          e.stopPropagation();
          card.classList.add("drag-over");
        });
        card.addEventListener("dragleave", () => card.classList.remove("drag-over"));
        card.addEventListener("drop", (e) => {
          e.preventDefault();
          e.stopPropagation();
          card.classList.remove("drag-over");
          if (draggedFolderId && draggedFolderId !== node.id) {
            moveFolderNode(draggedFolderId, node.id);
          }
          draggedFolderId = null;
        });

        const top = document.createElement("div");
        top.className = "tree-node-top";

        const nameInput = document.createElement("input");
        nameInput.type = "text";
        nameInput.className = "tree-node-name";
        nameInput.value = node.name || "";
        nameInput.placeholder = "Folder name...";
        nameInput.addEventListener("input", (e) => { node.name = e.target.value; });

        const btnUp = document.createElement("button");
        btnUp.className = "tree-mini-btn";
        btnUp.textContent = "↑";
        btnUp.title = "Move up";
        btnUp.disabled = idx === 0;
        btnUp.addEventListener("click", () => {
          if (idx > 0) { [nodes[idx - 1], nodes[idx]] = [nodes[idx], nodes[idx - 1]]; renderCustomTree(); }
        });

        const btnDown = document.createElement("button");
        btnDown.className = "tree-mini-btn";
        btnDown.textContent = "↓";
        btnDown.title = "Move down";
        btnDown.disabled = idx === nodes.length - 1;
        btnDown.addEventListener("click", () => {
          if (idx < nodes.length - 1) { [nodes[idx], nodes[idx + 1]] = [nodes[idx + 1], nodes[idx]]; renderCustomTree(); }
        });

        const btnSub = document.createElement("button");
        btnSub.className = "tree-mini-btn";
        btnSub.textContent = "+Sub";
        btnSub.title = "Add subfolder";
        btnSub.addEventListener("click", () => {
          node.children = node.children || [];
          node.children.push({ id: genNodeId(), name: "Subfolder", description: "", children: [] });
          renderCustomTree();
        });

        const btnDel = document.createElement("button");
        btnDel.className = "tree-mini-btn";
        btnDel.textContent = "✕";
        btnDel.title = "Delete folder";
        btnDel.addEventListener("click", () => {
          nodes.splice(idx, 1);
          renderCustomTree();
        });

        top.append(nameInput, btnUp, btnDown, btnSub, btnDel);

        const desc = document.createElement("textarea");
        desc.className = "tree-node-desc";
        desc.value = node.description || "";
        desc.placeholder = "Optional description: what kind of photos belong here?";
        desc.addEventListener("input", (e) => { node.description = e.target.value; });

        card.append(top, desc);
        wrap.appendChild(card);

        if (node.children?.length) {
          const childBox = document.createElement("div");
          childBox.className = "tree-node-children";
          buildNodes(node.children, childBox);
          wrap.appendChild(childBox);
        }
        parentEl.appendChild(wrap);
      });
    }

    buildNodes(customTree, container);
  }

  async function loadCustomTemplates() {
    try {
      const data = await api("/api/custom-organizer/templates");
      customTemplates = data.templates || [];
      const sel = $("customTplSelect");
      sel.innerHTML = "";
      customTemplates.forEach((t) => {
        const opt = document.createElement("option");
        opt.value = t.id;
        opt.textContent = t.builtin ? `★ ${t.name} (Starter)` : t.name;
        sel.appendChild(opt);
      });
    } catch {
      // ignore
    }
  }

  function reassignCustomPhoto(photoId, newFolderPath) {
    if (!customPreviewData) return;
    const item = (customPreviewData.assignments || []).find((a) => a.photo_id === photoId);
    if (!item || item.folder_path === newFolderPath) return;
    item.folder_path = newFolderPath;
    item.explanation = `Manually reassigned to '${newFolderPath}'.`;
    renderCustomPreview();
  }

  function renderCustomPreview() {
    if (!customPreviewData || customPreviewData.empty) {
      $("customPreviewEmpty").hidden = false;
      $("customPreviewArea").hidden = true;
      return;
    }
    $("customPreviewEmpty").hidden = true;
    $("customPreviewArea").hidden = false;

    const folders = customPreviewData.folders || [];
    const assignments = customPreviewData.assignments || [];
    $("customPreviewSummary").textContent = `AI Classification Preview — ${assignments.length} photo(s) across ${folders.length} custom folder(s). Reassign via dropdown or drag cards between folders before approving.`;

    const grouped = new Map();
    folders.forEach((f) => grouped.set(f.path, []));
    assignments.forEach((a) => {
      if (!grouped.has(a.folder_path)) grouped.set(a.folder_path, []);
      grouped.get(a.folder_path).push(a);
    });

    const box = $("customPreviewGroups");
    box.innerHTML = "";

    folders.forEach((f) => {
      const items = grouped.get(f.path) || [];
      const groupEl = document.createElement("div");
      groupEl.className = "custom-dest-group";

      groupEl.addEventListener("dragover", (e) => {
        if (draggedPhotoId == null) return;
        e.preventDefault();
        groupEl.classList.add("drag-over");
      });
      groupEl.addEventListener("dragleave", () => groupEl.classList.remove("drag-over"));
      groupEl.addEventListener("drop", (e) => {
        e.preventDefault();
        groupEl.classList.remove("drag-over");
        if (draggedPhotoId != null) {
          reassignCustomPhoto(draggedPhotoId, f.path);
          draggedPhotoId = null;
        }
      });

      const head = document.createElement("div");
      head.className = "custom-dest-head";
      head.innerHTML = `<div><strong>📁 ${escapeHtml(f.path)}</strong> ${f.description ? `<span class="muted" style="font-size:11.5px;margin-left:6px;">${escapeHtml(f.description)}</span>` : ""}</div><span class="nav-badge accent">${items.length}</span>`;
      groupEl.appendChild(head);

      const grid = document.createElement("div");
      grid.className = "custom-dest-grid";
      if (!items.length) {
        grid.innerHTML = '<div class="muted" style="font-size:12px;">No photos assigned here (drag a photo card here to assign).</div>';
      } else {
        items.forEach((it) => {
          const card = document.createElement("div");
          card.className = "custom-photo-item";
          card.draggable = true;
          card.addEventListener("dragstart", () => { draggedPhotoId = it.photo_id; });

          const opts = folders
            .map((fo) => `<option value="${escapeHtml(fo.path)}"${fo.path === it.folder_path ? " selected" : ""}>${escapeHtml(fo.path)}</option>`)
            .join("");

          card.innerHTML = `
            <img src="/api/photos/${it.photo_id}/thumbnail" alt="${escapeHtml(it.filename)}" loading="lazy" />
            <div class="custom-photo-body">
              <div class="custom-photo-row">
                <span class="card-filename" title="${escapeHtml(it.filename)}">${escapeHtml(it.filename)}</span>
                <span class="badge">${Math.round((it.confidence || 0.7) * 100)}%</span>
              </div>
              <div class="custom-photo-reason">${escapeHtml(it.explanation || "")}</div>
              <select class="select-ui full custom-reassign-sel" aria-label="Reassign destination folder">${opts}</select>
            </div>
          `;
          card.querySelector(".custom-reassign-sel").addEventListener("change", (e) => {
            reassignCustomPhoto(it.photo_id, e.target.value);
          });
          grid.appendChild(card);
        });
      }
      groupEl.appendChild(grid);
      box.appendChild(groupEl);
    });
  }

  function bindCustomOrgEvents() {
    $("navCustomOrg").addEventListener("click", (e) => {
      setActiveNav(e.currentTarget);
      switchView("custom-org", "Custom AI Folder Organizer");
      renderCustomTree();
      loadCustomTemplates();
    });

    $("btnCustomAddRoot").addEventListener("click", () => {
      customTree.push({ id: genNodeId(), name: `Folder_${customTree.length + 1}`, description: "", children: [] });
      renderCustomTree();
    });

    const rootDrop = $("customTreeRootDrop");
    rootDrop.addEventListener("dragover", (e) => {
      if (!draggedFolderId) return;
      e.preventDefault();
      rootDrop.classList.add("drag-over");
    });
    rootDrop.addEventListener("dragleave", () => rootDrop.classList.remove("drag-over"));
    rootDrop.addEventListener("drop", (e) => {
      e.preventDefault();
      rootDrop.classList.remove("drag-over");
      if (draggedFolderId) {
        moveFolderNode(draggedFolderId, null);
        draggedFolderId = null;
      }
    });

    $("btnCustomLoadTpl").addEventListener("click", () => {
      const id = $("customTplSelect").value;
      const tpl = customTemplates.find((t) => t.id === id);
      if (!tpl) return;
      customTree = JSON.parse(JSON.stringify(tpl.tree || []));
      renderCustomTree();
      showToast(`Loaded template "${tpl.name}"`, "success");
    });

    $("btnCustomSaveTpl").addEventListener("click", async () => {
      const name = window.prompt("Save custom folder structure as template name:");
      if (!name || !name.trim()) return;
      await withButtonLoading($("btnCustomSaveTpl"), "Saving...", async () => {
        await api("/api/custom-organizer/templates", {
          method: "POST",
          body: JSON.stringify({ name: name.trim(), tree: customTree }),
        });
        await loadCustomTemplates();
        showToast(`Saved reusable template "${name.trim()}"`, "success");
      });
    });

    $("btnCustomDelTpl").addEventListener("click", async () => {
      const id = $("customTplSelect").value;
      const tpl = customTemplates.find((t) => t.id === id);
      if (!tpl || tpl.builtin) {
        showToast("Starter templates cannot be deleted", "info");
        return;
      }
      await api(`/api/custom-organizer/templates/${tpl.db_id}`, { method: "DELETE" });
      await loadCustomTemplates();
      showToast(`Deleted template "${tpl.name}"`, "info");
    });

    $("btnCustomClassify").addEventListener("click", () => withButtonLoading($("btnCustomClassify"), "Classifying...", async () => {
      const scope = $("customPhotoScope").value;
      const payload = {
        tree: customTree,
        scope,
        photo_ids: scope === "selected" ? Array.from(state.selectedIds) : null,
      };
      const data = await api("/api/custom-organizer/classify", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      customPreviewData = data;
      $("customExecResult").hidden = true;
      renderCustomPreview();
      if (data.empty) showToast("No photos available for selected scope — scan a folder first", "info");
      else showToast(`AI classified ${data.total_photos} photo(s) into your custom structure`, "success");
    }));

    $("btnBrowseCustomTarget").addEventListener("click", () => withButtonLoading($("btnBrowseCustomTarget"), "Opening...", async () => {
      const picked = await pickFolderNativeFirst("Choose Destination Root Folder", $("customTargetRoot").value.trim(), "target");
      if (picked) $("customTargetRoot").value = picked;
    }));

    $("btnCustomExecute").addEventListener("click", async () => {
      if (!customPreviewData?.assignments?.length) return;
      const targetRoot = $("customTargetRoot").value.trim();
      if (!targetRoot) { showToast("Choose a destination directory first", "error"); return; }
      const operation = document.querySelector('input[name="customOrgOp"]:checked')?.value || "copy";
      let confirmMove = false;
      if (operation === "move") {
        confirmMove = window.confirm("Move original files into the custom folders? (Undo is available right after.)");
        if (!confirmMove) return;
      }
      await withButtonLoading($("btnCustomExecute"), "Creating folders...", async () => {
        const res = await api("/api/custom-organizer/execute", {
          method: "POST",
          body: JSON.stringify({
            target_root: targetRoot,
            project_folder_name: $("customProjectName").value.trim() || "Custom_Organized_Project",
            assignments: customPreviewData.assignments,
            all_folder_paths: customPreviewData.all_folder_paths || [],
            operation,
            confirm_move: confirmMove,
          }),
        });
        customLastBatchId = res.batch_id || "";
        lastOrganizedDir = res.project_dir || "";
        $("btnCustomRollback").hidden = !customLastBatchId;
        const box = $("customExecResult");
        box.hidden = false;
        box.innerHTML = `<strong>Approved &amp; Done!</strong> Organized <strong>${res.total_organized}</strong> photo(s) into <code>${escapeHtml(res.project_dir)}</code> (${res.folders_created} folders created via ${escapeHtml(res.operation.toUpperCase())}).`;
        await loadWorkflowSummary();
        showToast(`Created folders & organized ${res.total_organized} photo(s)`, "success");
      });
    });

    $("btnCustomRollback").addEventListener("click", () => withButtonLoading($("btnCustomRollback"), "Rolling back...", async () => {
      if (!customLastBatchId) return;
      await api("/api/custom-organizer/rollback", {
        method: "POST",
        body: JSON.stringify({ batch_id: customLastBatchId }),
      });
      customLastBatchId = "";
      $("btnCustomRollback").hidden = true;
      $("customExecResult").hidden = true;
      await loadWorkflowSummary();
      showToast("Custom folder organization rolled back cleanly", "success");
    }));
  }

  async function init() {
    bindEvents();
    bindV4Events();
    bindCustomOrgEvents();
    try {
      await ensureSessionToken();
      await loadPhotos();
      await loadWorkflowSummary();
    } catch (err) {
      showToast(err?.message || "Failed to connect to FrameVault engine", "error");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
