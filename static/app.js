(() => {
  const ALLOWED_EXTS = new Set([".pdf", ".png", ".jpg", ".jpeg", ".webp"]);

  const state = {
    user: null,
    authRole: "customer",
    authTab: "signin",
    policies: [],
    myClaims: [],
    queue: [],
    queueStatus: "all",
    queueVerdict: "",
    queueSearch: "",
    selectedCustomer: null,
    activeClaim: null,
    pendingDecisionVerdict: null,
    auditItems: [],
    adjustedPayout: null,
    selectedPolicyFile: null,
    selectedFiles: [],
    addDocsClaimId: null,
    addDocsFiles: [],
    uploadJobs: [],
  };

  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function fmtMoney(val, currency) {
    if (val == null) return "—";
    const num = Number(val);
    const str = Number.isFinite(num)
      ? num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
      : String(val);
    return currency ? `${currency} ${str}` : str;
  }

  function fmtDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleDateString(undefined, {
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  }

  function triageLabel(verdict) {
    if (verdict === "Escalate to Adjuster") return "Flagged";
    if (verdict === "Fast-Track Approve") return "Fast-Track";
    if (verdict === "Request More Info") return "Needs Info";
    return verdict || "";
  }

  function verdictBadgeClass(verdict) {
    if (verdict === "Fast-Track Approve" || verdict === "Approved") return "badge badge-approve";
    if (verdict === "Request More Info") return "badge badge-info";
    if (verdict === "Escalate to Adjuster" || verdict === "Rejected") return "badge badge-escalate";
    return "badge";
  }

  function outcomeBadgeClass(outcome) {
    if (outcome === "PASS") return "badge badge-approve";
    if (outcome === "NEEDS_INFO") return "badge badge-info";
    return "badge badge-escalate";
  }

  function showError(boxId, message) {
    const el = $(boxId);
    if (!el) return;
    if (!message) {
      el.textContent = "";
      el.classList.add("hidden");
    } else {
      el.textContent = message;
      el.classList.remove("hidden");
    }
  }

  async function api(url, options = {}) {
    const res = await fetch(url, options);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      const msg = data?.detail || `Request failed (${res.status})`;
      throw new Error(msg);
    }
    return data;
  }

  function renderUploadJobs() {
    const el = $("upload-jobs");
    if (!state.uploadJobs.length) {
      el.innerHTML = "";
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");
    el.innerHTML = state.uploadJobs
      .map((j) => {
        const cls =
          j.status === "done" ? "job-done" : j.status === "error" ? "job-error" : "";
        const icon =
          j.status === "running"
            ? '<span class="spinner" aria-hidden="true"></span>'
            : j.status === "done"
              ? "<strong>&#10003;</strong>"
              : "<strong>!</strong>";
        const dismiss =
          j.status !== "running"
            ? `<button type="button" class="file-remove" data-dismiss-job="${j.id}" aria-label="Dismiss">&times;</button>`
            : "";
        return `
          <div class="upload-job ${cls}">
            <div class="upload-job-left">${icon}<span>${esc(j.label)}</span></div>
            ${dismiss}
          </div>
        `;
      })
      .join("");
  }

  function runBackgroundUpload(initialLabel, taskFn, doneLabel) {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const job = { id, label: initialLabel, status: "running" };
    state.uploadJobs.unshift(job);
    renderUploadJobs();

    taskFn()
      .then(async () => {
        job.status = "done";
        job.label = doneLabel;
        renderUploadJobs();
        await loadCustomerData();
        setTimeout(() => {
          state.uploadJobs = state.uploadJobs.filter((j) => j.id !== id);
          renderUploadJobs();
        }, 3500);
      })
      .catch((err) => {
        job.status = "error";
        job.label = `${initialLabel} failed: ${err.message}`;
        renderUploadJobs();
      });
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  function docCountsText(counts) {
    if (!counts) return "";
    const parts = [];
    if (counts.prescription) parts.push(`${counts.prescription} Rx`);
    if (counts.bill) parts.push(`${counts.bill} Bill${counts.bill > 1 ? "s" : ""}`);
    if (counts.other) parts.push(`${counts.other} Other`);
    return parts.join(" · ") || "0 files";
  }

  // --- View Switching ---

  function renderSession() {
    showError("app-error", "");
    const loggedIn = Boolean(state.user);

    $("topbar").classList.toggle("hidden", !loggedIn);
    $("auth-view").classList.toggle("hidden", loggedIn);
    $("user-pill").classList.toggle("hidden", !loggedIn);
    $("logout-btn").classList.toggle("hidden", !loggedIn);
    $("voice-assistant-btn").classList.toggle("hidden", !loggedIn || state.user?.role !== "reviewer");
    $("assistant-panel").classList.add("hidden");
    stopLiveAssistant();
    $("customer-view").classList.add("hidden");
    $("reviewer-queue-view").classList.add("hidden");
    $("reviewer-detail-view").classList.add("hidden");

    if (!loggedIn) {
      syncAuthForm();
      return;
    }

    $("user-pill").textContent =
      state.user.role === "reviewer"
        ? "Claims Adjuster"
        : state.user.display_name || state.user.username;

    if (state.user.role === "customer") {
      $("customer-view").classList.remove("hidden");
      loadCustomerData();
    } else {
      $("reviewer-queue-view").classList.remove("hidden");
      loadReviewerQueue();
    }
  }

  // --- Customer Views ---

  async function loadCustomerData() {
    try {
      const [policies, claims] = await Promise.all([api("/api/policies"), api("/api/my-claims")]);
      state.policies = policies;
      state.myClaims = claims;
      renderPolicies();
      renderMyClaims();
    } catch (err) {
      showError("app-error", err.message);
    }
  }

  function renderPolicies() {
    const container = $("my-policies-list");
    if (!state.policies.length) {
      container.innerHTML =
        '<p class="muted">No policies saved yet. Click "+ Add Policy" to upload a Policy PDF.</p>';
      return;
    }

    container.innerHTML = state.policies
      .map((p) => {
        const title = p.policy_number || p.filename;
        const dates =
          p.policy_start_date && p.policy_end_date
            ? `${p.policy_start_date} to ${p.policy_end_date}`
            : "Dates not extracted";
        const copay = p.copay_percentage != null ? `${p.copay_percentage}% co-pay` : "Co-pay —";
        const sublimit =
          p.opd_sublimit != null
            ? `Sub-limit ${fmtMoney(p.opd_sublimit, p.currency)}`
            : "Sub-limit —";
        const opd =
          p.opd_covered === true
            ? '<span class="badge badge-approve">OPD Covered</span>'
            : p.opd_covered === false
              ? '<span class="badge badge-escalate">No OPD</span>'
              : '<span class="badge">OPD Unclear</span>';

        return `
          <div class="row-card">
            <div class="row-main">
              <div class="row-title">
                <span>${esc(title)}</span>
                ${opd}
              </div>
              <div class="row-meta">
                <span>${esc(p.insured_name || "Insured not extracted")}</span>
                <span>${esc(dates)}</span>
                <span>${esc(copay)}</span>
                <span>${esc(sublimit)}</span>
              </div>
            </div>
            <div class="row-right">
              <a class="btn btn-secondary btn-sm" href="/api/policies/${encodeURIComponent(p.policy_id)}/document" target="_blank" rel="noopener">View PDF</a>
              <button type="button" class="btn btn-danger btn-sm" data-delete-policy="${esc(p.policy_id)}">Delete</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function customerStatusBadge(c) {
    if (c.status_label !== "Final Decision") {
      return '<span class="badge">Under Review</span>';
    }
    if (c.verdict === "Approved" || c.verdict === "Fast-Track Approve") {
      return '<span class="badge badge-approve">Approved</span>';
    }
    if (c.verdict === "Request More Info") {
      return '<span class="badge badge-info">More Info Needed</span>';
    }
    if (c.verdict === "Rejected") {
      return '<span class="badge badge-escalate">Rejected</span>';
    }
    return '<span class="badge badge-escalate">In Specialist Review</span>';
  }

  function renderMyClaims() {
    const container = $("my-claims-list");
    if (!state.myClaims.length) {
      container.innerHTML =
        '<p class="muted">No claims submitted yet. Add a policy first, then click "+ New Claim".</p>';
      return;
    }

    container.innerHTML = state.myClaims
      .map((c) => {
        const payoutHtml =
          c.status_label === "Final Decision" &&
          (c.verdict === "Approved" || c.verdict === "Fast-Track Approve")
            ? `<div class="claim-payout"><span class="claim-payout-label">Payout</span><strong class="claim-payout-amount">${esc(fmtMoney(c.final_payout, c.currency))}</strong></div>`
            : "";

        return `
          <div class="row-card clickable" data-open-cust-claim="${esc(c.claim_id)}">
            <div class="row-main">
              <div class="row-title">
                <code>${esc(c.claim_id)}</code>
                ${customerStatusBadge(c)}
              </div>
              <div class="row-meta">
                <span>Policy: ${esc(c.policy_number || c.policy_id)}</span>
                <span>${esc(docCountsText(c.doc_counts))}</span>
                <span>Submitted ${esc(fmtDate(c.created_at))}</span>
              </div>
            </div>
            <div class="row-right">
              ${payoutHtml}
            </div>
          </div>
        `;
      })
      .join("");
  }

  function populateClaimPolicySelect() {
    const select = $("claim-policy-select");
    if (!state.policies.length) {
      select.innerHTML = '<option value="">Add a policy in My Policies first</option>';
      $("claim-submit-btn").disabled = true;
      return;
    }
    select.innerHTML = state.policies
      .map((p) => {
        const label = p.policy_number
          ? `${p.policy_number} (${p.insured_name || p.filename})`
          : p.filename;
        return `<option value="${esc(p.policy_id)}">${esc(label)}</option>`;
      })
      .join("");
    $("claim-submit-btn").disabled = false;
  }

  function isAllowedFile(f) {
    if (!f || !f.name || f.name.startsWith(".")) return false;
    const dot = f.name.lastIndexOf(".");
    const ext = dot >= 0 ? f.name.slice(dot).toLowerCase() : "";
    return ALLOWED_EXTS.has(ext);
  }

  function fmtSize(bytes) {
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }

  async function extractDroppedFiles(dataTransfer) {
    const items = Array.from(dataTransfer?.items || []);
    if (items.length && typeof items[0].webkitGetAsEntry === "function") {
      const files = [];
      async function walk(entry) {
        if (!entry) return;
        if (entry.isFile) {
          const f = await new Promise((resolve) => entry.file(resolve, () => resolve(null)));
          if (f) files.push(f);
        } else if (entry.isDirectory) {
          const reader = entry.createReader();
          while (true) {
            const batch = await new Promise((resolve) =>
              reader.readEntries(resolve, () => resolve([]))
            );
            if (!batch.length) break;
            for (const child of batch) await walk(child);
          }
        }
      }
      for (const item of items) {
        const entry = item.webkitGetAsEntry();
        if (entry) await walk(entry);
      }
      return files;
    }
    return Array.from(dataTransfer?.files || []);
  }

  function setPolicyFile(file) {
    if (!file) {
      state.selectedPolicyFile = null;
      $("policy-selected-file").classList.add("hidden");
      $("policy-selected-file").innerHTML = "";
      $("policy-submit-btn").disabled = true;
      return;
    }
    if (!isAllowedFile(file)) {
      showError("policy-modal-error", "Unsupported file type. Upload a PDF, PNG, JPEG, or WebP.");
      return;
    }
    showError("policy-modal-error", "");
    state.selectedPolicyFile = file;
    $("policy-selected-file").classList.remove("hidden");
    $("policy-selected-file").innerHTML = `
      <span>${esc(file.name)}</span>
      <span class="file-item-meta">
        <span class="muted">${fmtSize(file.size)}</span>
        <button type="button" class="file-remove" id="remove-policy-file" aria-label="Remove file">&times;</button>
      </span>
    `;
    $("policy-submit-btn").disabled = false;
  }

  function addSelectedFiles(fileList) {
    const existingKeys = new Set(state.selectedFiles.map((f) => `${f.name}:${f.size}`));
    let skipped = 0;
    for (const f of Array.from(fileList || [])) {
      if (!isAllowedFile(f)) {
        if (f && f.name && !f.name.startsWith(".")) skipped += 1;
        continue;
      }
      const key = `${f.name}:${f.size}`;
      if (!existingKeys.has(key)) {
        existingKeys.add(key);
        state.selectedFiles.push(f);
      }
    }
    if (skipped > 0 && !state.selectedFiles.length) {
      showError("claim-modal-error", "No supported files found. Upload PDF, PNG, JPEG, or WebP.");
    } else {
      showError("claim-modal-error", "");
    }
    renderSelectedFiles();
  }

  function renderSelectedFiles() {
    const ul = $("selected-files-list");
    const summary = $("selected-files-summary");
    if (!state.selectedFiles.length) {
      ul.innerHTML = "";
      ul.classList.add("hidden");
      summary.innerHTML = "";
      summary.classList.add("hidden");
      return;
    }
    const totalBytes = state.selectedFiles.reduce((acc, f) => acc + f.size, 0);
    summary.classList.remove("hidden");
    summary.innerHTML = `
      <span>${state.selectedFiles.length} file${state.selectedFiles.length > 1 ? "s" : ""} selected (${fmtSize(totalBytes)})</span>
      <button type="button" class="btn btn-ghost btn-sm" id="clear-claim-files">Clear all</button>
    `;
    ul.classList.remove("hidden");
    ul.innerHTML = state.selectedFiles
      .map(
        (f, idx) => `
          <li>
            <span>${esc(f.name)}</span>
            <span class="file-item-meta">
              <span class="muted">${fmtSize(f.size)}</span>
              <button type="button" class="file-remove" data-remove-claim-file="${idx}" aria-label="Remove ${esc(f.name)}">&times;</button>
            </span>
          </li>
        `
      )
      .join("");
  }

  // --- Reviewer Views ---

  async function loadReviewerQueue() {
    try {
      state.queue = await api("/api/claims");
      renderReviewerQueue();
    } catch (err) {
      showError("app-error", err.message);
    }
  }

  function renderReviewerQueue() {
    const pendingCount = state.queue.filter((c) => c.adjuster_status === "pending").length;
    const approveCount = state.queue.filter((c) => c.verdict === "Fast-Track Approve").length;
    const infoCount = state.queue.filter((c) => c.verdict === "Request More Info").length;
    const escCount = state.queue.filter((c) => c.verdict === "Escalate to Adjuster").length;

    $("kpi-pending").textContent = String(pendingCount);
    $("kpi-approve").textContent = String(approveCount);
    $("kpi-needs-info").textContent = String(infoCount);
    $("kpi-escalated").textContent = String(escCount);

    const q = state.queueSearch.trim().toLowerCase();
    const filtered = state.queue.filter((c) => {
      if (state.queueStatus === "pending" && c.adjuster_status !== "pending") return false;
      if (state.queueStatus === "reviewed" && c.adjuster_status === "pending") return false;
      if (state.queueVerdict && c.verdict !== state.queueVerdict) return false;
      if (q) {
        const hay = `${c.claim_id} ${c.customer_name} ${c.policy_number || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const hasFilters = state.queueStatus !== "all" || Boolean(state.queueVerdict) || Boolean(q);
    $("queue-clear-btn").classList.toggle("hidden", !hasFilters);

    const container = $("queue-list");
    const backBtn = $("queue-back-customers-btn");
    const heading = $("queue-heading");

    const verdictRank = {
      "Escalate to Adjuster": 0,
      "Request More Info": 1,
      "Fast-Track Approve": 2,
    };

    function sortClaims(list) {
      return [...list].sort((a, b) => {
        const aPend = a.adjuster_status === "pending" ? 0 : 1;
        const bPend = b.adjuster_status === "pending" ? 0 : 1;
        if (aPend !== bPend) return aPend - bPend;
        const aRank = verdictRank[a.verdict] ?? 3;
        const bRank = verdictRank[b.verdict] ?? 3;
        if (aRank !== bRank) return aRank - bRank;
        return new Date(b.created_at) - new Date(a.created_at);
      });
    }

    // Customer-specific Claims view
    if (state.selectedCustomer) {
      const custClaims = sortClaims(
        filtered.filter(
          (c) =>
            (c.submitted_by || c.customer_name || "").toLowerCase() ===
            state.selectedCustomer.key
        )
      );
      backBtn.classList.remove("hidden");
      heading.textContent = `${state.selectedCustomer.name}'s Claims`;

      if (!custClaims.length) {
        container.innerHTML = '<p class="muted">No claims match the current filter for this customer.</p>';
        return;
      }

      container.innerHTML = custClaims
        .map((c) => {
          const isFinalized =
            c.final_verdict === "Approved" ||
            c.final_verdict === "Fast-Track Approve" ||
            c.final_verdict === "Rejected";
          const finalLabel =
            c.final_verdict === "Fast-Track Approve" ? "Approved" : c.final_verdict;
          const titleBadge = isFinalized
            ? `<span class="${verdictBadgeClass(finalLabel)}">${esc(finalLabel)}</span>`
            : `<span class="${verdictBadgeClass(c.verdict)}">${esc(triageLabel(c.verdict))}</span>`;
          const rightStatus = isFinalized
            ? ""
            : c.final_verdict === "Request More Info"
              ? '<span class="badge badge-info">More Info</span>'
              : '<span class="badge">Pending</span>';
          return `
            <div class="row-card clickable" data-open-claim="${esc(c.claim_id)}">
              <div class="row-main">
                <div class="row-title">
                  <code>${esc(c.claim_id)}</code>
                  ${titleBadge}
                </div>
                <div class="row-meta">
                  <span>Policy: ${esc(c.policy_number || c.policy_id)}</span>
                  <span>${esc(docCountsText(c.doc_counts))}</span>
                  <span>${esc(fmtDate(c.created_at))}</span>
                </div>
              </div>
              <div class="row-right">
                <div class="claim-payout">
                  <span class="claim-payout-label">${isFinalized ? "Payout" : "Est. Payout"}</span>
                  <strong class="claim-payout-amount">${esc(fmtMoney(c.final_payout, c.currency))}</strong>
                </div>
                ${rightStatus}
              </div>
            </div>
          `;
        })
        .join("");
      return;
    }

    // Top-level Customers list view
    backBtn.classList.add("hidden");
    heading.textContent = "Customers";

    if (!filtered.length) {
      container.innerHTML = '<p class="muted">No claims match the current filter.</p>';
      return;
    }

    const groups = new Map();
    for (const c of filtered) {
      const key = (c.submitted_by || c.customer_name || "unknown").toLowerCase();
      if (!groups.has(key)) {
        groups.set(key, { key, name: c.customer_name || c.submitted_by, claims: [] });
      }
      groups.get(key).claims.push(c);
    }

    const sortedGroups = Array.from(groups.values()).map((g) => {
      g.pending = g.claims.filter((c) => c.adjuster_status === "pending").length;
      g.escalated = g.claims.filter((c) => c.verdict === "Escalate to Adjuster").length;
      g.needsInfo = g.claims.filter((c) => c.verdict === "Request More Info").length;
      g.latest = g.claims.reduce(
        (max, c) => (new Date(c.created_at) > new Date(max) ? c.created_at : max),
        g.claims[0].created_at
      );
      return g;
    });

    sortedGroups.sort((a, b) => {
      if ((b.pending > 0) !== (a.pending > 0)) return b.pending > 0 ? 1 : -1;
      if (b.pending !== a.pending) return b.pending - a.pending;
      return a.name.localeCompare(b.name);
    });

    container.innerHTML = sortedGroups
      .map((g) => {
        const total = g.claims.length;
        const pendingBadge =
          g.pending > 0
            ? `<span class="badge badge-info">${g.pending} pending</span>`
            : '<span class="badge badge-approve">All reviewed</span>';
        const alertParts = [];
        if (g.escalated) alertParts.push(`${g.escalated} flagged`);
        if (g.needsInfo) alertParts.push(`${g.needsInfo} needs info`);

        return `
          <div class="row-card clickable" data-open-customer="${esc(g.key)}" data-customer-name="${esc(g.name)}">
            <div class="row-main">
              <div class="row-title">
                <span>${esc(g.name)}</span>
                ${pendingBadge}
              </div>
              <div class="row-meta">
                <span>${total} claim${total > 1 ? "s" : ""}</span>
                ${alertParts.length ? `<span>${esc(alertParts.join(" · "))}</span>` : ""}
                <span>Latest ${esc(fmtDate(g.latest))}</span>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function liveScopeTag() {
    if (state.activeClaim?.claim_id) return `${state.activeClaim.claim_id} + Queue`;
    if (state.selectedCustomer?.name) return `${state.selectedCustomer.name}'s Claims`;
    return "All Claims";
  }

  function notifyLiveContext() {
    if (liveWs && liveWs.readyState === WebSocket.OPEN) {
      liveWs.send(
        JSON.stringify({
          type: "context_update",
          claim_id: state.activeClaim?.claim_id || "",
          customer_key: state.selectedCustomer?.key || "",
          customer_name: state.selectedCustomer?.name || "",
          queue_status: state.queueStatus || "all",
          queue_verdict: state.queueVerdict || "",
          queue_search: state.queueSearch || "",
        })
      );
    }
  }

  function notifyLiveQueueRefresh(claimId) {
    if (liveWs && liveWs.readyState === WebSocket.OPEN) {
      liveWs.send(JSON.stringify({ type: "queue_refresh", claim_id: claimId || "" }));
    }
  }

  function notifyLiveAuditUpdate(info = {}) {
    if (!liveWs || liveWs.readyState !== WebSocket.OPEN || !state.activeClaim) return;
    const payoutVal =
      state.adjustedPayout != null
        ? state.adjustedPayout.toFixed(2)
        : state.activeClaim.payout?.final_payout != null
          ? Number(state.activeClaim.payout.final_payout).toFixed(2)
          : null;
    liveWs.send(
      JSON.stringify({
        type: "audit_update",
        claim_id: state.activeClaim.claim_id,
        matched_item: info.matched_item || null,
        not_found: info.not_found || null,
        available_items: info.available_items || null,
        new_payout: payoutVal,
        currency: state.activeClaim.payout?.currency || "",
        reset_all: Boolean(info.reset_all),
      })
    );
  }

  function levenshtein(a, b) {
    const m = a.length;
    const n = b.length;
    const dp = Array.from({ length: m + 1 }, (_, i) => [i]);
    for (let j = 1; j <= n; j++) dp[0][j] = j;
    for (let i = 1; i <= m; i++) {
      for (let j = 1; j <= n; j++) {
        dp[i][j] = Math.min(
          dp[i - 1][j] + 1,
          dp[i][j - 1] + 1,
          dp[i - 1][j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1)
        );
      }
    }
    return dp[m][n];
  }

  function findAuditItem(query) {
    const q = (query || "").trim().toLowerCase();
    if (!q || !state.auditItems.length) return null;
    // 1. Direct substring match
    const sub = state.auditItems.find((it) => (it.desc || "").toLowerCase().includes(q));
    if (sub) return sub;
    // 2. Token overlap / prefix match
    const qTokens = q.split(/[^a-z0-9]+/).filter((t) => t.length >= 3);
    if (qTokens.length) {
      const tokMatch = state.auditItems.find((it) => {
        const dTokens = (it.desc || "").toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
        return qTokens.some((qt) =>
          dTokens.some((dt) => dt.startsWith(qt) || qt.startsWith(dt))
        );
      });
      if (tokMatch) return tokMatch;
      // 3. Edit-distance fallback for slight voice misspellings (e.g. "Azithromicin")
      let best = null;
      let bestDist = Infinity;
      for (const it of state.auditItems) {
        const dTokens = (it.desc || "").toLowerCase().split(/[^a-z0-9]+/).filter((t) => t.length >= 4);
        for (const qt of qTokens) {
          if (qt.length < 4) continue;
          const maxDist = qt.length >= 7 ? 2 : 1;
          for (const dt of dTokens) {
            const dist = levenshtein(qt, dt);
            if (dist <= maxDist && dist < bestDist) {
              bestDist = dist;
              best = it;
            }
          }
        }
      }
      if (best) return best;
    }
    return null;
  }

  async function openClaimDetail(claimId, { notifyLive = true } = {}) {
    try {
      showError("app-error", "");
      const claim = await api(`/api/claims/${encodeURIComponent(claimId)}`);
      state.activeClaim = claim;
      $("reviewer-queue-view").classList.add("hidden");
      $("reviewer-detail-view").classList.remove("hidden");
      renderClaimDetail(claim);
      if (notifyLive) notifyLiveContext();
    } catch (err) {
      showError("app-error", err.message);
    }
  }

  const FIELD_LABELS = {
    policy_number: "Policy Number",
    insured_name: "Insured Name",
    policy_start_date: "Policy Start",
    policy_end_date: "Policy End",
    waiting_period_days: "Waiting Period",
    opd_covered: "OPD Coverage",
    copay_percentage: "Co-Pay %",
    opd_sublimit: "OPD Sub-Limit",
    currency: "Currency",
    patient_name: "Patient Name",
    doctor_name: "Doctor Name",
    prescription_date: "Rx Date",
    doctor_signature_present: "Doctor Signature",
    invoice_number: "Invoice #",
    vendor_name: "Vendor",
    bill_date: "Bill Date",
    discount_amount: "Discount",
    tax_amount: "Tax",
    total_amount: "Grand Total",
  };

  function humanFieldLabel(field) {
    if (!field) return "";
    if (FIELD_LABELS[field]) return FIELD_LABELS[field];
    const lineMatch = field.match(/^line_items\[(\d+)\]\.(.+)$/);
    if (lineMatch) {
      const subMap = {
        description: "Description",
        quantity: "Qty",
        unit_price: "Unit Price",
        line_total: "Total",
      };
      return `Item ${lineMatch[1]} ${subMap[lineMatch[2]] || lineMatch[2]}`;
    }
    const rxMatch = field.match(/^prescribed_medicines\[(\d+)\]\.(.+)$/);
    if (rxMatch) {
      const subMap = { name: "Medicine", dosage: "Dosage", quantity: "Qty" };
      return `Rx #${rxMatch[1]} ${subMap[rxMatch[2]] || rxMatch[2]}`;
    }
    return field
      .replaceAll("_", " ")
      .replace(/\b\w/g, (ch) => ch.toUpperCase());
  }

  function resolveDocKey(claim, rawDocType) {
    const docs = claim.documents || {};
    if (docs[rawDocType]) return rawDocType;
    if (docs[`${rawDocType}_1`]) return `${rawDocType}_1`;
    return null;
  }

  function renderEvidenceDrawer(claim, citations) {
    if (!citations || !citations.length) return "";
    const grouped = new Map();
    for (const c of citations) {
      const key = c.doc_type || "document";
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(c);
    }

    const groupsHtml = Array.from(grouped.entries())
      .map(([docType, items]) => {
        const docKey = resolveDocKey(claim, docType);
        const label = docTabLabel(docType);
        const headerBtn = docKey
          ? `<button type="button" class="evidence-doc-link" data-jump-doc="${esc(docKey)}">${esc(label)} &#8599;</button>`
          : `<span class="evidence-doc-title">${esc(label)}</span>`;

        const rowsHtml = items
          .map(
            (c) => `
              <tr>
                <td class="ev-field">${esc(humanFieldLabel(c.field))}</td>
                <td class="ev-quote">${c.source_quote ? `"${esc(c.source_quote)}"` : '<span class="muted">—</span>'}</td>
                <td class="ev-page">${c.page_number ? `p.${c.page_number}` : ""}</td>
              </tr>
            `
          )
          .join("");

        return `
          <div class="evidence-group">
            <div class="evidence-group-head">${headerBtn}</div>
            <table class="evidence-table">
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
        `;
      })
      .join("");

    return `
      <details class="evidence-drawer">
        <summary>Source Evidence (${citations.length})</summary>
        <div class="evidence-groups">${groupsHtml}</div>
      </details>
    `;
  }

  function docTabLabel(key) {
    if (key === "policy") return "Policy";
    const [cat, idx] = key.split("_");
    const prefix = cat === "prescription" ? "Prescription" : cat === "bill" ? "Bill" : "Other";
    return idx ? `${prefix} ${idx}` : prefix;
  }

  function showClaimDocument(claim, docKey) {
    const meta = claim.documents[docKey];
    if (!meta) return;

    document.querySelectorAll("#doc-tabs .doc-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.docKey === docKey);
    });

    const caption = $("doc-caption");
    if (meta.classification_reason) {
      caption.textContent = `${meta.filename} — ${meta.classification_reason}`;
      caption.classList.remove("hidden");
    } else {
      caption.textContent = meta.filename;
      caption.classList.remove("hidden");
    }

    const url = `/api/claims/${encodeURIComponent(claim.claim_id)}/documents/${encodeURIComponent(docKey)}`;
    $("doc-open-link").href = url;
    const isImage = (meta.content_type || "").startsWith("image/");
    const iframe = $("doc-iframe");
    const img = $("doc-img");
    if (isImage) {
      iframe.classList.add("hidden");
      iframe.src = "about:blank";
      img.classList.remove("hidden");
      img.src = url;
    } else {
      img.classList.add("hidden");
      img.src = "";
      iframe.classList.remove("hidden");
      iframe.src = url;
    }
  }

  function buildAuditItems(claim) {
    const bills = claim.extracted?.bills || [];
    const matches = [...(claim.medicine_matches || [])];
    const items = [];
    let matchCursor = 0;

    bills.forEach((bill, bIdx) => {
      const billKey = bills.length === 1 && claim.documents?.bill ? "bill" : `bill_${bIdx + 1}`;
      const billLabel = `Bill ${bIdx + 1}`;
      (bill.line_items || []).forEach((li, lIdx) => {
        const desc = li.description?.value || "[Illegible item]";
        const qty = li.quantity?.status === "found" && li.quantity?.value != null ? Number(li.quantity.value) : null;
        const unitPrice =
          li.unit_price?.status === "found" && li.unit_price?.value != null
            ? Number(li.unit_price.value)
            : null;
        const amount =
          li.line_total?.status === "found" && li.line_total?.value != null
            ? Number(li.line_total.value)
            : 0;
        const effectiveUnit =
          unitPrice != null ? unitPrice : qty && qty > 0 ? amount / qty : null;

        let status = "Covered";
        let statusCls = "badge badge-approve";
        let included = true;
        let rxQty = null;

        if (li.item_type === "medicine") {
          const m = matches[matchCursor] || null;
          matchCursor += 1;
          if (!m || m.match_type === "unmatched") {
            status = "Unprescribed";
            statusCls = "badge badge-escalate";
            included = false;
          } else if (m.match_type === "illegible") {
            status = "Illegible";
            statusCls = "badge badge-info";
            included = false;
          } else if (m.match_type === "brand_generic_equiv") {
            status = "Substitution";
            statusCls = "badge badge-info";
            included = false;
          } else if (
            m.billed_qty != null &&
            m.prescribed_qty != null &&
            Number(m.billed_qty) > Number(m.prescribed_qty)
          ) {
            status = "Over-Qty";
            statusCls = "badge badge-escalate";
            included = false;
            rxQty = Number(m.prescribed_qty);
          } else if (m.prescribed_qty != null) {
            rxQty = Number(m.prescribed_qty);
            if (m.billed_qty != null && Number(m.billed_qty) < Number(m.prescribed_qty)) {
              status = "Partial Fill";
            }
          }
        } else if (li.item_type === "consultation") {
          status = "Covered";
          statusCls = "badge badge-approve";
          included = true;
        } else {
          status = "Excluded";
          statusCls = "badge";
          included = false;
        }

        items.push({
          id: `${bIdx}-${lIdx}`,
          billKey,
          billLabel,
          desc,
          itemType: li.item_type,
          billedQty: qty,
          rxQty,
          unitPrice: effectiveUnit,
          approvedQty: qty,
          defaultApprovedQty: qty,
          amount,
          status,
          statusCls,
          defaultIncluded: included,
          included,
        });
      });
    });
    return items;
  }

  function renderPayoutGrid(claim, customCalc) {
    const p = claim.payout;
    const dec = claim.adjuster_decision;
    const savedOverride =
      dec &&
      dec.approved_payout != null &&
      (dec.final_verdict === "Approved" || dec.final_verdict === "Fast-Track Approve");

    const totalBilled = customCalc ? customCalc.totalBilled : Number(p.total_billed || 0);
    const excluded = customCalc ? customCalc.excluded : Number(p.excluded_non_covered || 0);
    const eligible = customCalc ? customCalc.eligible : Number(p.eligible_amount || 0);
    const copayDed = customCalc ? customCalc.copayDeducted : Number(p.copay_deducted || 0);
    const finalPay = customCalc
      ? customCalc.finalPayout
      : savedOverride
        ? Number(dec.approved_payout)
        : Number(p.final_payout || 0);

    const finalLabel = customCalc
      ? "Adjusted Payout"
      : savedOverride
        ? "Approved Payout"
        : "Final Payout";

    $("reset-payout-btn").classList.toggle("hidden", !customCalc);
    $("payout-grid").innerHTML = [
      { label: "Total Billed", val: fmtMoney(totalBilled, p.currency) },
      { label: "Excluded", val: fmtMoney(excluded, p.currency) },
      { label: "Eligible", val: fmtMoney(eligible, p.currency) },
      {
        label: `Co-Pay (${p.copay_percentage ?? "—"}%)`,
        val: `-${fmtMoney(copayDed, p.currency)}`,
      },
      {
        label: "Sub-Limit",
        val: p.opd_sublimit != null ? fmtMoney(p.opd_sublimit, p.currency) : "—",
      },
      { label: finalLabel, val: fmtMoney(finalPay, p.currency), hi: true },
    ]
      .map(
        (item) => `
          <div class="payout-item ${item.hi ? "highlight" : ""}">
            <span>${esc(item.label)}</span>
            <strong>${esc(item.val)}</strong>
          </div>
        `
      )
      .join("");
  }

  function itemEligibleAmount(it) {
    if (!it.included) return 0;
    if (it.billedQty != null && it.billedQty > 0 && it.approvedQty != null) {
      if (it.approvedQty === it.billedQty) return it.amount;
      const calc =
        it.unitPrice != null
          ? it.approvedQty * it.unitPrice
          : it.amount * (it.approvedQty / it.billedQty);
      return Math.max(0, Math.round(calc * 100) / 100);
    }
    return it.amount;
  }

  function recalcAdjustedPayout(claim) {
    const anyChanged = state.auditItems.some(
      (it) => it.included !== it.defaultIncluded || it.approvedQty !== it.defaultApprovedQty
    );
    if (!anyChanged) {
      state.adjustedPayout = null;
      renderPayoutGrid(claim, null);
      return;
    }
    const totalBilled = state.auditItems.reduce((s, it) => s + it.amount, 0);
    const eligible =
      Math.round(state.auditItems.reduce((s, it) => s + itemEligibleAmount(it), 0) * 100) / 100;
    const excluded = Math.max(0, Math.round((totalBilled - eligible) * 100) / 100);
    const copayPct = claim.payout?.copay_percentage != null ? Number(claim.payout.copay_percentage) : 0;
    const copayDeducted = Math.round(eligible * (copayPct / 100) * 100) / 100;
    const afterCopay = Math.max(0, Math.round((eligible - copayDeducted) * 100) / 100);
    const sublimit = claim.payout?.opd_sublimit != null ? Number(claim.payout.opd_sublimit) : null;
    const finalPayout = sublimit != null ? Math.min(afterCopay, sublimit) : afterCopay;

    state.adjustedPayout = finalPayout;
    renderPayoutGrid(claim, {
      totalBilled,
      excluded,
      eligible,
      copayDeducted,
      finalPayout,
    });
  }

  function renderAuditTable(claim, isFinalized) {
    const sec = $("line-items-section");
    const wrap = $("line-items-wrap");
    if (!state.auditItems.length) {
      sec.classList.add("hidden");
      wrap.innerHTML = "";
      return;
    }
    sec.classList.remove("hidden");
    const curr = claim.payout?.currency || "";
    const rows = state.auditItems
      .map((it) => {
        const disabledAttr = isFinalized ? "disabled" : "";
        const checkedAttr = it.included ? "checked" : "";
        const rowCls = it.included ? "" : "row-excluded";
        const displayAmount = it.included ? itemEligibleAmount(it) : it.amount;
        const rxHint =
          it.rxQty != null
            ? !isFinalized && it.billedQty > it.rxQty && it.approvedQty !== it.rxQty
              ? `<button type="button" class="qty-match-rx" data-match-rx="${esc(it.id)}">Cap to Rx (${it.rxQty})</button>`
              : `<span class="audit-qty-hint">Rx: ${it.rxQty}</span>`
            : "";
        const qtyCell =
          it.billedQty != null && it.billedQty > 0
            ? `<div class="audit-qty-cell">
                 <div class="qty-stepper">
                   <button type="button" class="qty-step-btn" data-qty-step="-1" data-qty-id="${esc(it.id)}" ${disabledAttr} aria-label="Decrease quantity">&minus;</button>
                   <input type="number" class="audit-qty-input" data-audit-qty="${esc(it.id)}" min="0" max="${it.billedQty}" step="1" value="${it.approvedQty ?? it.billedQty}" ${disabledAttr} aria-label="Approved quantity for ${esc(it.desc)}" />
                   <button type="button" class="qty-step-btn" data-qty-step="1" data-qty-id="${esc(it.id)}" ${disabledAttr} aria-label="Increase quantity">+</button>
                 </div>
                 ${rxHint}
               </div>`
            : "—";
        return `
          <tr class="${rowCls}">
            <td>
              <input type="checkbox" class="audit-check" data-audit-id="${esc(it.id)}" ${checkedAttr} ${disabledAttr} aria-label="Include ${esc(it.desc)}" />
            </td>
            <td>
              <button type="button" class="evidence-doc-link" data-jump-doc="${esc(it.billKey)}">${esc(it.billLabel)}</button>
            </td>
            <td>
              <span>${esc(it.desc)}</span>
              <span class="audit-item-sub">${esc(it.itemType)}</span>
            </td>
            <td class="num">${qtyCell}</td>
            <td><span class="${it.statusCls}">${esc(it.status)}</span></td>
            <td class="num" data-audit-amount="${esc(it.id)}">${esc(fmtMoney(displayAmount, curr))}</td>
          </tr>
        `;
      })
      .join("");

    wrap.innerHTML = `
      <table class="audit-table">
        <thead>
          <tr>
            <th></th>
            <th>Bill</th>
            <th>Line Item</th>
            <th class="num">Qty</th>
            <th>Status</th>
            <th class="num">Amount</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
  }

  function renderClaimDetail(claim) {
    $("detail-customer-name").textContent = claim.customer_name;
    $("detail-claim-id").textContent = claim.claim_id;
    $("detail-policy-num").textContent = claim.policy_number ? `Policy ${claim.policy_number}` : "";

    const effectiveVerdict = claim.adjuster_decision?.final_verdict || claim.verdict;
    const badge = $("detail-verdict-badge");
    badge.className = verdictBadgeClass(effectiveVerdict);
    badge.textContent =
      claim.adjuster_decision?.final_verdict === "Fast-Track Approve"
        ? "Approved"
        : triageLabel(effectiveVerdict);

    // Duplicate Invoice Alert Banner
    const dupBox = $("duplicate-alert-box");
    const dupAlerts = claim.duplicate_invoice_alerts || [];
    if (dupAlerts.length) {
      dupBox.classList.remove("hidden");
      dupBox.innerHTML = `
        <strong>Duplicate Invoice Alert</strong>
        <ul>${dupAlerts.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>
      `;
    } else {
      dupBox.classList.add("hidden");
      dupBox.innerHTML = "";
    }

    // Document Authenticity / Tampering Alert Banner
    const authBox = $("authenticity-alert-box");
    const authAlerts = claim.authenticity_alerts || [];
    if (authAlerts.length) {
      authBox.classList.remove("hidden");
      authBox.innerHTML =
        `<strong>Document Authenticity Alert</strong>` +
        authAlerts
          .map((a) => {
            const riskCls = a.risk_level === "high" ? "badge badge-escalate" : "badge badge-info";
            const riskText = a.risk_level === "high" ? "High Risk" : "Medium Risk";
            const signals = (a.signals || []).length
              ? `<ul>${a.signals.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>`
              : a.summary
                ? `<p style="margin:4px 0 0; color:var(--text);">${esc(a.summary)}</p>`
                : "";
            return `
              <div class="authenticity-item">
                <div class="authenticity-alert-head">
                  <button type="button" class="evidence-doc-link" data-jump-doc="${esc(a.doc_key)}">${esc(docTabLabel(a.doc_key))} (${esc(a.filename)}) &#8599;</button>
                  <span class="${riskCls}">${riskText}</span>
                </div>
                ${signals}
              </div>
            `;
          })
          .join("");
    } else {
      authBox.classList.add("hidden");
      authBox.innerHTML = "";
    }

    // Document Tabs
    const keys = Object.keys(claim.documents || {});
    const tabsEl = $("doc-tabs");
    tabsEl.innerHTML = keys
      .map(
        (k) => `<button type="button" class="doc-tab" data-doc-key="${esc(k)}">${esc(docTabLabel(k))}</button>`
      )
      .join("");
    if (keys.length) {
      showClaimDocument(claim, keys[0]);
    }

    const dec = claim.adjuster_decision;
    const isFinalized =
      dec &&
      (dec.final_verdict === "Approved" ||
        dec.final_verdict === "Fast-Track Approve" ||
        dec.final_verdict === "Rejected");

    // Payout Breakdown & Interactive Line-Item Audit Table
    state.auditItems = buildAuditItems(claim);
    state.adjustedPayout = null;
    renderPayoutGrid(claim, null);
    renderAuditTable(claim, Boolean(isFinalized));

    // Incomplete packet notice (avoids 6 repetitive open rule cards when Rx or Bill is missing)
    const rxCount = (claim.extracted?.prescriptions || []).length;
    const billCount = (claim.extracted?.bills || []).length;
    const otherDocs = Object.values(claim.documents || {}).filter((d) => d.category === "other");
    const incompletePacket = rxCount === 0 || billCount === 0;

    let packetBannerHtml = "";
    if (incompletePacket) {
      const missingParts = [];
      if (rxCount === 0) missingParts.push("Doctor's Prescription");
      if (billCount === 0) missingParts.push("Pharmacy / Clinic Bill");
      const otherNote = otherDocs.length
        ? ` Unrecognized file(s): ${otherDocs.map((d) => d.filename).join(", ")}.`
        : "";
      packetBannerHtml = `
        <div class="packet-warning">
          <strong>Incomplete Claim Packet</strong>
          <p>Missing: ${esc(missingParts.join(" and "))}.${esc(otherNote)} Request the missing document(s) from the policyholder.</p>
        </div>
      `;
    }

    // 6 Rule Checks
    $("rules-list").innerHTML =
      packetBannerHtml +
      (claim.rule_results || [])
        .map((r) => {
          const seen = new Set();
          const findings = [];
          for (const raw of [r.summary, ...(r.details || [])]) {
            const text = (raw || "").trim();
            const norm = text.replace(/\.$/, "").toLowerCase();
            if (text && !seen.has(norm)) {
              seen.add(norm);
              findings.push(text);
            }
          }
          const findingsHtml =
            findings.length > 1
              ? `<ul class="rule-findings">${findings.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>`
              : `<p class="rule-summary">${esc(findings[0] || "")}</p>`;
          const evidenceHtml = renderEvidenceDrawer(claim, r.citations);
          const openAttr =
            r.outcome === "PASS" || (incompletePacket && r.outcome === "NEEDS_INFO") ? "" : "open";
          return `
            <details class="rule-card" ${openAttr}>
              <summary>
                <span>${r.rule_number}. ${esc(r.name)}</span>
                <span class="${outcomeBadgeClass(r.outcome)}">${esc(r.outcome)}</span>
              </summary>
              <div class="rule-body">
                ${findingsHtml}
                ${evidenceHtml}
              </div>
            </details>
          `;
        })
        .join("");

    // Adjuster Decision
    showError("decision-error", "");
    const statusEl = $("decision-status");
    const lockedEl = $("decision-locked");
    const formEl = $("decision-form");

    if (isFinalized) {
      const label = dec.final_verdict === "Fast-Track Approve" ? "Approved" : dec.final_verdict;
      const payoutSummary =
        label === "Approved" && dec.approved_payout != null
          ? `<p class="decision-locked-note"><strong>Approved Payout:</strong> ${esc(fmtMoney(dec.approved_payout, claim.payout?.currency))}</p>`
          : "";
      statusEl.classList.add("hidden");
      formEl.classList.add("hidden");
      lockedEl.classList.remove("hidden");
      lockedEl.innerHTML = `
        <div class="decision-locked-head">
          <span class="${verdictBadgeClass(label)}">${esc(label)}</span>
          <span class="muted">Finalized ${esc(fmtDate(dec.decided_at))}</span>
        </div>
        ${payoutSummary}
        ${dec.note ? `<p class="decision-locked-note">${esc(dec.note)}</p>` : ""}
      `;
    } else {
      lockedEl.classList.add("hidden");
      lockedEl.innerHTML = "";
      formEl.classList.remove("hidden");
      if (dec) {
        statusEl.textContent = `More info requested${dec.note ? ` — ${dec.note}` : ""}`;
        statusEl.classList.remove("hidden");
      } else {
        statusEl.textContent = "";
        statusEl.classList.add("hidden");
      }
      $("decision-note").value = dec?.note || "";
    }
  }

  function openDecisionModal(verdict, prefillNote = null) {
    if (!state.activeClaim) return;
    state.pendingDecisionVerdict = verdict;
    const isApprove = verdict === "Approved";
    const isReject = verdict === "Rejected";

    $("decision-modal-title").textContent = isApprove
      ? "Approve Claim"
      : isReject
        ? "Reject Claim"
        : "Request More Info";

    const summaryEl = $("decision-modal-summary");
    if (isApprove) {
      const payAmt =
        state.adjustedPayout != null
          ? state.adjustedPayout
          : Number(state.activeClaim.payout?.final_payout || 0);
      summaryEl.textContent = `Approved payout: ${fmtMoney(payAmt, state.activeClaim.payout?.currency)}`;
      summaryEl.classList.remove("hidden");
    } else {
      summaryEl.textContent = "";
      summaryEl.classList.add("hidden");
    }

    $("decision-modal-label").textContent = isReject
      ? "Rejection Reason (required)"
      : "Message for Policyholder (optional)";
    $("decision-note").placeholder = isApprove
      ? "Optional approval note for the policyholder..."
      : isReject
        ? "Explain why this claim is being rejected..."
        : "Specify what missing or corrected documents are needed...";
    $("decision-note").value =
      prefillNote !== null ? prefillNote : state.activeClaim.adjuster_decision?.note || "";

    const submitBtn = $("decision-modal-submit");
    submitBtn.textContent = isApprove
      ? "Confirm Approval"
      : isReject
        ? "Confirm Rejection"
        : "Send Request";
    submitBtn.className = isApprove
      ? "btn btn-approve"
      : isReject
        ? "btn btn-reject"
        : "btn btn-info";
    showError("decision-modal-error", "");
    openModal("decision-modal");
    $("decision-note").focus();
  }

  async function saveDecision(finalVerdict, noteText = "") {
    if (!state.activeClaim) return false;
    const note = (noteText || "").trim();
    const errBox = finalVerdict === "Approved" ? "decision-error" : "decision-modal-error";
    if (finalVerdict === "Rejected" && !note) {
      showError(errBox, "Please enter a reason before rejecting this claim.");
      $("decision-note").focus();
      return false;
    }
    showError("decision-error", "");
    showError("decision-modal-error", "");
    const rec = state.activeClaim.verdict;
    const matchesRec =
      (rec === "Fast-Track Approve" && finalVerdict === "Approved") ||
      (rec === "Request More Info" && finalVerdict === "Request More Info");
    const action = matchesRec ? "confirmed" : "overridden";
    const body = {
      action,
      final_verdict: finalVerdict,
      note,
    };
    if (finalVerdict === "Approved" && state.adjustedPayout != null) {
      body.approved_payout = state.adjustedPayout.toFixed(2);
    }
    try {
      const updated = await api(
        `/api/claims/${encodeURIComponent(state.activeClaim.claim_id)}/decision`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      );
      state.activeClaim = updated;
      renderClaimDetail(updated);
      notifyLiveQueueRefresh(updated.claim_id);
      return true;
    } catch (err) {
      showError(errBox, err.message);
      return false;
    }
  }

  // --- Event Listeners ---

  const EYE_ICON =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/></svg>';
  const EYE_OFF_ICON =
    '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.94 10.94 0 0 1 12 19c-6.5 0-10-7-10-7a21.77 21.77 0 0 1 5.06-5.94"/><path d="M9.9 4.24A10.94 10.94 0 0 1 12 5c6.5 0 10 7 10 7a21.77 21.77 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

  document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = $(btn.dataset.togglePassword);
      if (!input) return;
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      btn.innerHTML = showing ? EYE_ICON : EYE_OFF_ICON;
      btn.setAttribute("aria-label", showing ? "Show password" : "Hide password");
    });
  });

  function syncAuthForm() {
    document.querySelectorAll("[data-auth-role]").forEach((b) => {
      b.classList.toggle("active", b.dataset.authRole === state.authRole);
    });
    const isReviewer = state.authRole === "reviewer";
    if (isReviewer) state.authTab = "signin";
    $("auth-mode-tabs").classList.toggle("hidden", isReviewer);
    document.querySelectorAll("[data-auth-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.authTab === state.authTab);
    });
    $("login-form").classList.toggle("hidden", state.authTab !== "signin");
    $("register-form").classList.toggle("hidden", state.authTab !== "register");
    $("login-submit").textContent = isReviewer ? "Sign In as Adjuster" : "Sign In";
    if (isReviewer) {
      $("login-username").value = "reviewer";
      $("login-password").value = "reviewer123";
    } else {
      $("login-username").value = "";
      $("login-password").value = "";
    }
    showError("auth-error", "");
  }

  document.querySelectorAll("[data-auth-role]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.authRole = btn.dataset.authRole;
      syncAuthForm();
    });
  });

  document.querySelectorAll("[data-auth-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.authTab = btn.dataset.authTab;
      syncAuthForm();
    });
  });

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showError("auth-error", "");
    $("login-submit").disabled = true;
    try {
      state.user = await api("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: $("login-username").value,
          password: $("login-password").value,
          role: state.authRole,
        }),
      });
      $("login-form").reset();
      renderSession();
    } catch (err) {
      showError("auth-error", err.message);
    } finally {
      $("login-submit").disabled = false;
    }
  });

  $("register-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showError("auth-error", "");
    $("register-submit").disabled = true;
    try {
      state.user = await api("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          full_name: $("reg-fullname").value,
          username: $("reg-username").value,
          password: $("reg-password").value,
        }),
      });
      $("register-form").reset();
      renderSession();
    } catch (err) {
      showError("auth-error", err.message);
    } finally {
      $("register-submit").disabled = false;
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    state.user = null;
    state.selectedCustomer = null;
    state.activeClaim = null;
    renderSession();
  });

  // Customer Tabs
  document.querySelectorAll("[data-cust-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.custTab;
      document.querySelectorAll("[data-cust-tab]").forEach((b) => {
        b.classList.toggle("active", b.dataset.custTab === tab);
      });
      $("customer-claims-panel").classList.toggle("hidden", tab !== "claims");
      $("customer-policies-panel").classList.toggle("hidden", tab !== "policies");
    });
  });

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeModal(backdrop.id);
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop").forEach((m) => closeModal(m.id));
    }
  });

  // Adjuster Real-Time Live Voice Assistant (WebSocket <-> Gemini Live API)
  let liveWs = null;
  let liveMicStream = null;
  let liveMicCtx = null;
  let liveMicProcessor = null;
  let livePlayCtx = null;
  let liveNextPlayTime = 0;
  let liveActiveSources = [];
  let liveSpeakingUntil = 0;
  let liveInText = "";
  let liveOutText = "";
  let liveTurnDone = false;

  function clearLivePlayback() {
    liveActiveSources.forEach((s) => {
      try {
        s.stop();
      } catch {}
    });
    liveActiveSources = [];
    liveSpeakingUntil = 0;
    if (livePlayCtx) liveNextPlayTime = livePlayCtx.currentTime;
    const stopBtn = $("assistant-stop-btn");
    if (stopBtn) stopBtn.classList.add("hidden");
  }

  function schedulePcm24k(arrayBuffer) {
    if (!livePlayCtx) {
      livePlayCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
      liveNextPlayTime = livePlayCtx.currentTime;
    }
    if (livePlayCtx.state === "suspended") livePlayCtx.resume();
    const int16 = new Int16Array(arrayBuffer);
    if (!int16.length) return;
    const float32 = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768;

    const buffer = livePlayCtx.createBuffer(1, float32.length, 24000);
    buffer.copyToChannel(float32, 0);
    const src = livePlayCtx.createBufferSource();
    src.buffer = buffer;
    src.connect(livePlayCtx.destination);
    const startAt = Math.max(livePlayCtx.currentTime + 0.02, liveNextPlayTime);
    src.start(startAt);
    liveNextPlayTime = startAt + buffer.duration;
    const remainingMs = Math.max(0, (liveNextPlayTime - livePlayCtx.currentTime) * 1000);
    liveSpeakingUntil = Math.max(liveSpeakingUntil, performance.now() + remainingMs + 350);
    liveActiveSources.push(src);
    const stopBtn = $("assistant-stop-btn");
    if (stopBtn) stopBtn.classList.remove("hidden");
    src.onended = () => {
      liveActiveSources = liveActiveSources.filter((s) => s !== src);
      if (!liveActiveSources.length) {
        liveSpeakingUntil = Math.max(liveSpeakingUntil, performance.now() + 300);
        if (stopBtn) stopBtn.classList.add("hidden");
      }
    };
  }

  function downsampleTo16kPcm(float32, inRate) {
    const ratio = inRate / 16000;
    const outLen = Math.floor(float32.length / ratio);
    const out = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const sample = Math.max(-1, Math.min(1, float32[Math.floor(i * ratio)]));
      out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    return out.buffer;
  }

  function stopLiveAssistant() {
    clearLivePlayback();
    if (liveMicProcessor) {
      liveMicProcessor.disconnect();
      liveMicProcessor = null;
    }
    if (liveMicCtx) {
      liveMicCtx.close().catch(() => {});
      liveMicCtx = null;
    }
    if (liveMicStream) {
      liveMicStream.getTracks().forEach((t) => t.stop());
      liveMicStream = null;
    }
    if (livePlayCtx) {
      livePlayCtx.close().catch(() => {});
      livePlayCtx = null;
    }
    if (liveWs) {
      try {
        liveWs.close();
      } catch {}
      liveWs = null;
    }
    const btn = $("voice-assistant-btn");
    const lbl = $("voice-assistant-label");
    if (btn) {
      btn.classList.remove("recording");
      btn.disabled = false;
    }
    if (lbl) lbl.textContent = "Voice Assistant";
    const panel = $("assistant-panel");
    if (panel) panel.classList.add("hidden");
  }

  async function toggleVoiceAssistant() {
    if (liveWs) {
      stopLiveAssistant();
      return;
    }

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showError("app-error", "Microphone recording is not supported in this browser.");
      return;
    }

    showError("app-error", "");
    const btn = $("voice-assistant-btn");
    const lbl = $("voice-assistant-label");
    btn.disabled = true;
    lbl.textContent = "Connecting...";

    try {
      liveMicStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
      });

      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const params = new URLSearchParams();
      if (state.activeClaim?.claim_id) params.set("claim_id", state.activeClaim.claim_id);
      if (state.selectedCustomer?.key) params.set("customer_key", state.selectedCustomer.key);
      const qs = params.toString() ? `?${params.toString()}` : "";
      const ws = new WebSocket(`${proto}//${location.host}/api/assistant/live${qs}`);
      ws.binaryType = "arraybuffer";
      liveWs = ws;
      liveInText = "";
      liveOutText = "";
      liveTurnDone = false;

      ws.onmessage = (ev) => {
        if (ev.data instanceof ArrayBuffer) {
          schedulePcm24k(ev.data);
          return;
        }
        let msg = null;
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (msg.type === "ready") {
          btn.disabled = false;
          btn.classList.add("recording");
          lbl.textContent = "Live · Stop";
          $("assistant-question").textContent = `Live Voice (${liveScopeTag()}) — speak your question...`;
          $("assistant-answer").textContent = "";
          $("assistant-panel").classList.remove("hidden");

          liveMicCtx = new (window.AudioContext || window.webkitAudioContext)();
          const source = liveMicCtx.createMediaStreamSource(liveMicStream);
          liveMicProcessor = liveMicCtx.createScriptProcessor(4096, 1, 1);
          const muteGain = liveMicCtx.createGain();
          muteGain.gain.value = 0;
          liveMicProcessor.onaudioprocess = (e) => {
            if (!liveWs || liveWs.readyState !== WebSocket.OPEN) return;
            // Echo gate: avoid streaming speaker playback back into Gemini VAD on laptops with weak AEC
            if (liveActiveSources.length > 0 || performance.now() < liveSpeakingUntil) return;
            const pcm = downsampleTo16kPcm(
              e.inputBuffer.getChannelData(0),
              liveMicCtx.sampleRate
            );
            liveWs.send(pcm);
          };
          source.connect(liveMicProcessor);
          liveMicProcessor.connect(muteGain);
          muteGain.connect(liveMicCtx.destination);
        } else if (msg.type === "interrupted") {
          clearLivePlayback();
          liveOutText = "";
          liveTurnDone = false;
        } else if (msg.type === "input_transcript") {
          if (liveTurnDone) {
            liveInText = "";
            liveOutText = "";
            liveTurnDone = false;
          }
          liveInText = (liveInText + " " + msg.text).trim();
          $("assistant-question").textContent = `You (${liveScopeTag()}): "${liveInText}"`;
        } else if (msg.type === "output_transcript") {
          if (liveTurnDone) {
            liveOutText = "";
            liveTurnDone = false;
          }
          liveOutText = (liveOutText + msg.text).trim();
          $("assistant-answer").textContent = liveOutText;
        } else if (msg.type === "turn_complete") {
          liveTurnDone = true;
        } else if (msg.type === "ui_action") {
          if (msg.action === "filter_queue") {
            if (state.activeClaim) {
              state.activeClaim = null;
              $("reviewer-detail-view").classList.add("hidden");
              $("reviewer-queue-view").classList.remove("hidden");
            }
            if (msg.clear) {
              state.queueStatus = "all";
              state.queueVerdict = "";
              state.queueSearch = "";
              $("queue-search").value = "";
            } else {
              if (msg.status) state.queueStatus = msg.status;
              if (typeof msg.verdict === "string") {
                state.queueVerdict = msg.verdict === "all" ? "" : msg.verdict;
              }
              if (typeof msg.search === "string") {
                state.queueSearch = msg.search;
                $("queue-search").value = msg.search;
              }
            }
            document.querySelectorAll("#queue-status-pills .filter-pill").forEach((p) => {
              p.classList.toggle("active", p.dataset.status === state.queueStatus);
            });
            loadReviewerQueue();
          } else if (msg.action === "cancel_decision") {
            state.pendingDecisionVerdict = null;
            closeModal("decision-modal");
          } else if (msg.action === "open_customer_claims" && msg.customer_key) {
            state.activeClaim = null;
            state.selectedCustomer = {
              key: msg.customer_key,
              name: msg.customer_name || msg.customer_key,
            };
            $("reviewer-detail-view").classList.add("hidden");
            $("reviewer-queue-view").classList.remove("hidden");
            loadReviewerQueue();
          } else if (msg.action === "go_back") {
            if (state.activeClaim) {
              state.activeClaim = null;
              $("reviewer-detail-view").classList.add("hidden");
              $("reviewer-queue-view").classList.remove("hidden");
              loadReviewerQueue();
            } else if (state.selectedCustomer) {
              state.selectedCustomer = null;
              renderReviewerQueue();
            }
          } else if (msg.action === "show_all_customers") {
            state.activeClaim = null;
            state.selectedCustomer = null;
            $("reviewer-detail-view").classList.add("hidden");
            $("reviewer-queue-view").classList.remove("hidden");
            loadReviewerQueue();
          } else if (msg.action === "open_claim" && msg.claim_id) {
            openClaimDetail(msg.claim_id, { notifyLive: false });
          } else if (msg.action === "show_document" && msg.doc_key && state.activeClaim) {
            const resolved = resolveDocKey(state.activeClaim, msg.doc_key) || msg.doc_key;
            showClaimDocument(state.activeClaim, resolved);
          } else if (msg.action === "prepare_decision" && state.activeClaim) {
            openDecisionModal(msg.verdict || "Request More Info", msg.note ?? "");
          } else if (msg.action === "update_line_item" && state.activeClaim) {
            const dec = state.activeClaim.adjuster_decision;
            const locked =
              dec &&
              (dec.final_verdict === "Approved" ||
                dec.final_verdict === "Fast-Track Approve" ||
                dec.final_verdict === "Rejected");
            if (!locked) {
              if (msg.reset_all) {
                state.auditItems.forEach((it) => {
                  it.included = it.defaultIncluded;
                  it.approvedQty = it.defaultApprovedQty;
                });
                state.adjustedPayout = null;
                renderPayoutGrid(state.activeClaim, null);
                renderAuditTable(state.activeClaim, false);
                notifyLiveAuditUpdate({ reset_all: true });
              } else {
                const target = findAuditItem(msg.item_name);
                if (target) {
                  if (msg.quantity != null) {
                    applyAuditQty(target.id, Number(msg.quantity));
                  } else if (typeof msg.included === "boolean") {
                    target.included = msg.included;
                    if (target.included && target.approvedQty === 0 && target.billedQty != null) {
                      target.approvedQty =
                        target.rxQty != null
                          ? Math.min(target.rxQty, target.billedQty)
                          : target.billedQty;
                    }
                    renderAuditTable(state.activeClaim, false);
                    recalcAdjustedPayout(state.activeClaim);
                    notifyLiveAuditUpdate({ matched_item: target.desc });
                  }
                } else {
                  notifyLiveAuditUpdate({
                    not_found: msg.item_name || "",
                    available_items: state.auditItems.map((it) => it.desc),
                  });
                }
              }
            }
          } else if (msg.action === "download_report") {
            triggerReportDownload(msg.claim_id || state.activeClaim?.claim_id);
          } else if (msg.action === "stop_assistant") {
            stopLiveAssistant();
          } else if (msg.action === "confirm_decision" && state.activeClaim && state.pendingDecisionVerdict) {
            const modalOpen = !$("decision-modal").classList.contains("hidden");
            if (modalOpen) {
              saveDecision(state.pendingDecisionVerdict, $("decision-note").value).then((ok) => {
                if (ok) {
                  state.pendingDecisionVerdict = null;
                  closeModal("decision-modal");
                }
              });
            }
          }
        } else if (msg.type === "error") {
          showError("app-error", msg.message || "Live Voice Assistant error.");
          stopLiveAssistant();
        }
      };

      ws.onerror = () => {
        showError("app-error", "Unable to connect to Live Voice Assistant.");
        stopLiveAssistant();
      };

      ws.onclose = () => {
        if (liveWs === ws) stopLiveAssistant();
      };
    } catch {
      showError("app-error", "Microphone permission was denied or no microphone was found.");
      stopLiveAssistant();
    }
  }

  $("voice-assistant-btn").addEventListener("click", toggleVoiceAssistant);
  $("assistant-stop-btn").addEventListener("click", () => {
    clearLivePlayback();
    $("assistant-stop-btn").classList.add("hidden");
  });
  $("assistant-close-btn").addEventListener("click", () => {
    stopLiveAssistant();
    $("assistant-panel").classList.add("hidden");
  });

  $("open-policy-modal-btn").addEventListener("click", () => {
    $("policy-form").reset();
    $("policy-file-input").value = "";
    setPolicyFile(null);
    showError("policy-modal-error", "");
    openModal("policy-modal");
  });

  $("policy-file-input").addEventListener("change", (e) => {
    setPolicyFile(e.target.files?.[0] || null);
  });

  const policyDz = $("policy-dropzone");
  policyDz.addEventListener("dragover", (e) => {
    e.preventDefault();
    policyDz.classList.add("dragover");
  });
  policyDz.addEventListener("dragleave", () => policyDz.classList.remove("dragover"));
  policyDz.addEventListener("drop", (e) => {
    e.preventDefault();
    policyDz.classList.remove("dragover");
    const file = e.dataTransfer?.files?.[0];
    if (file) setPolicyFile(file);
  });

  $("policy-selected-file").addEventListener("click", (e) => {
    if (e.target.closest("#remove-policy-file")) {
      $("policy-file-input").value = "";
      setPolicyFile(null);
    }
  });

  $("upload-jobs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-dismiss-job]");
    if (!btn) return;
    state.uploadJobs = state.uploadJobs.filter((j) => j.id !== btn.dataset.dismissJob);
    renderUploadJobs();
  });

  $("policy-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const file = state.selectedPolicyFile;
    if (!file) return;
    closeModal("policy-modal");
    const fd = new FormData();
    fd.append("file", file);
    runBackgroundUpload(
      `Extracting policy "${file.name}"...`,
      () => api("/api/policies", { method: "POST", body: fd }),
      `Policy "${file.name}" saved.`
    );
  });

  $("my-policies-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-delete-policy]");
    if (!btn) return;
    if (
      !window.confirm(
        "Remove this saved policy from your account? Previously submitted claims will not be affected."
      )
    ) {
      return;
    }
    const policyId = btn.dataset.deletePolicy;
    try {
      await api(`/api/policies/${encodeURIComponent(policyId)}`, { method: "DELETE" });
      await loadCustomerData();
    } catch (err) {
      showError("app-error", err.message);
    }
  });

  $("open-claim-modal-btn").addEventListener("click", () => {
    state.selectedFiles = [];
    renderSelectedFiles();
    $("claim-files-input").value = "";
    $("claim-folder-input").value = "";
    showError("claim-modal-error", "");
    populateClaimPolicySelect();
    openModal("claim-modal");
  });

  $("claim-files-input").addEventListener("change", (e) => {
    addSelectedFiles(e.target.files);
    e.target.value = "";
  });
  $("claim-folder-input").addEventListener("change", (e) => {
    addSelectedFiles(e.target.files);
    e.target.value = "";
  });

  const dz = $("claim-dropzone");
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", async (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const files = await extractDroppedFiles(e.dataTransfer);
    addSelectedFiles(files);
  });

  $("selected-files-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-remove-claim-file]");
    if (!btn) return;
    const idx = Number(btn.dataset.removeClaimFile);
    if (Number.isInteger(idx)) {
      state.selectedFiles.splice(idx, 1);
      renderSelectedFiles();
    }
  });

  $("selected-files-summary").addEventListener("click", (e) => {
    if (e.target.closest("#clear-claim-files")) {
      state.selectedFiles = [];
      renderSelectedFiles();
    }
  });

  $("claim-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const policyId = $("claim-policy-select").value;
    if (!policyId) {
      showError("claim-modal-error", "Select a saved policy first.");
      return;
    }
    if (!state.selectedFiles.length) {
      showError("claim-modal-error", "Select at least one prescription or bill file.");
      return;
    }
    const files = [...state.selectedFiles];
    closeModal("claim-modal");
    const fd = new FormData();
    fd.append("policy_id", policyId);
    for (const file of files) {
      fd.append("files", file, file.name);
    }
    runBackgroundUpload(
      `Processing claim (${files.length} file${files.length > 1 ? "s" : ""})...`,
      () => api("/api/claims", { method: "POST", body: fd }),
      "Claim submitted and queued for review."
    );
  });

  $("refresh-my-claims-btn").addEventListener("click", loadCustomerData);
  $("refresh-policies-btn").addEventListener("click", loadCustomerData);

  // Additional Documents Upload (Request More Info)
  function renderAddDocsFiles() {
    const ul = $("add-docs-file-list");
    if (!state.addDocsFiles.length) {
      ul.innerHTML = "";
      ul.classList.add("hidden");
      return;
    }
    ul.classList.remove("hidden");
    ul.innerHTML = state.addDocsFiles
      .map(
        (f, idx) => `
          <li>
            <span>${esc(f.name)}</span>
            <span class="file-item-meta">
              <span class="muted">${fmtSize(f.size)}</span>
              <button type="button" class="file-remove" data-remove-add-doc="${idx}" aria-label="Remove ${esc(f.name)}">&times;</button>
            </span>
          </li>
        `
      )
      .join("");
  }

  function appendAddDocsFiles(fileList) {
    const existing = new Set(state.addDocsFiles.map((f) => `${f.name}:${f.size}`));
    for (const f of Array.from(fileList || [])) {
      if (!isAllowedFile(f)) continue;
      const key = `${f.name}:${f.size}`;
      if (!existing.has(key)) {
        existing.add(key);
        state.addDocsFiles.push(f);
      }
    }
    renderAddDocsFiles();
  }

  function showCustomerClaimDoc(claim, docKey) {
    const doc = (claim.documents || []).find((d) => d.doc_key === docKey);
    if (!doc) return;
    document.querySelectorAll("#cust-doc-tabs .doc-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.custDocKey === docKey);
    });
    const url = `/api/claims/${encodeURIComponent(claim.claim_id)}/documents/${encodeURIComponent(docKey)}`;
    $("cust-doc-open-link").href = url;
    const isImage = /\.(png|jpe?g|webp)$/i.test(doc.filename || "");
    const iframe = $("cust-doc-iframe");
    const img = $("cust-doc-img");
    if (isImage) {
      iframe.classList.add("hidden");
      iframe.src = "about:blank";
      img.classList.remove("hidden");
      img.src = url;
    } else {
      img.classList.add("hidden");
      img.src = "";
      iframe.classList.remove("hidden");
      iframe.src = url;
    }
  }

  function openCustomerClaimModal(claimId) {
    const claim = state.myClaims.find((c) => c.claim_id === claimId);
    if (!claim) return;
    state.activeCustomerClaim = claim;

    $("cust-detail-id").textContent = claim.claim_id;
    $("cust-detail-badge").innerHTML = customerStatusBadge(claim);
    $("cust-detail-policy").textContent = `Policy ${claim.policy_number || claim.policy_id}`;
    showError("cust-detail-error", "");

    const metaParts = [];
    if (claim.adjuster_note) {
      const noteVariant =
        claim.verdict === "Rejected"
          ? "note-reject"
          : claim.verdict === "Request More Info"
            ? "note-info"
            : claim.verdict === "Approved" || claim.verdict === "Fast-Track Approve"
              ? "note-approve"
              : "";
      const noteHeading =
        claim.verdict === "Rejected"
          ? "Rejection Reason"
          : claim.verdict === "Request More Info"
            ? "Message from Adjuster"
            : "Adjuster Note";
      metaParts.push(
        `
          <div class="adjuster-note-card ${noteVariant}">
            <span class="adjuster-note-label">${esc(noteHeading)}</span>
            <p class="adjuster-note-text">${esc(claim.adjuster_note)}</p>
          </div>
        `
      );
    }
    if (
      claim.status_label === "Final Decision" &&
      (claim.verdict === "Approved" || claim.verdict === "Fast-Track Approve")
    ) {
      metaParts.push(
        `<div class="payout-highlight-card"><span>Approved Payout</span><strong>${esc(fmtMoney(claim.final_payout, claim.currency))}</strong></div>`
      );
    }
    if (claim.missing_or_flagged_items && claim.missing_or_flagged_items.length) {
      metaParts.push(
        `<div class="info-callout"><strong>Additional Info Requested</strong><ul>${claim.missing_or_flagged_items
          .map((item) => `<li>${esc(item)}</li>`)
          .join("")}</ul></div>`
      );
    }
    metaParts.push(
      `
        <div class="meta-kv">
          <div class="meta-kv-row"><span>Submitted</span><strong>${esc(fmtDate(claim.created_at))}</strong></div>
          <div class="meta-kv-row"><span>Policy</span><strong>${esc(claim.policy_number || claim.policy_id)}</strong></div>
          <div class="meta-kv-row"><span>Documents</span><strong>${esc(docCountsText(claim.doc_counts))}</strong></div>
        </div>
      `
    );
    if (claim.status_label !== "Final Decision") {
      metaParts.push(
        '<p class="muted" style="margin: 0;">Your claim is currently being reviewed by a claims adjuster. You will see the decision here once finalized.</p>'
      );
    }
    $("cust-detail-meta").innerHTML = metaParts.join("");

    const docs = claim.documents || [];
    $("cust-doc-tabs").innerHTML = docs
      .map(
        (d) =>
          `<button type="button" class="doc-tab" data-cust-doc-key="${esc(d.doc_key)}">${esc(docTabLabel(d.doc_key))}</button>`
      )
      .join("");
    if (docs.length) {
      showCustomerClaimDoc(claim, docs[0].doc_key);
    }

    const canUpload =
      claim.status_label === "Final Decision" && claim.verdict === "Request More Info";
    $("cust-detail-actions").classList.toggle("hidden", !canUpload);
    openModal("customer-claim-modal");
  }

  $("my-claims-list").addEventListener("click", (e) => {
    const row = e.target.closest("[data-open-cust-claim]");
    if (row) openCustomerClaimModal(row.dataset.openCustClaim);
  });

  $("cust-doc-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cust-doc-key]");
    if (btn && state.activeCustomerClaim) {
      showCustomerClaimDoc(state.activeCustomerClaim, btn.dataset.custDocKey);
    }
  });

  $("cust-detail-upload-btn").addEventListener("click", () => {
    if (!state.activeCustomerClaim) return;
    closeModal("customer-claim-modal");
    state.addDocsClaimId = state.activeCustomerClaim.claim_id;
    state.addDocsFiles = [];
    $("add-docs-title").textContent = `Upload Missing Documents (${state.addDocsClaimId})`;
    $("add-docs-input").value = "";
    renderAddDocsFiles();
    showError("add-docs-error", "");
    openModal("add-docs-modal");
  });

  $("add-docs-input").addEventListener("change", (e) => {
    appendAddDocsFiles(e.target.files);
    e.target.value = "";
  });

  const addDz = $("add-docs-dropzone");
  addDz.addEventListener("dragover", (e) => {
    e.preventDefault();
    addDz.classList.add("dragover");
  });
  addDz.addEventListener("dragleave", () => addDz.classList.remove("dragover"));
  addDz.addEventListener("drop", async (e) => {
    e.preventDefault();
    addDz.classList.remove("dragover");
    const files = await extractDroppedFiles(e.dataTransfer);
    appendAddDocsFiles(files);
  });

  $("add-docs-file-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-remove-add-doc]");
    if (!btn) return;
    const idx = Number(btn.dataset.removeAddDoc);
    if (Number.isInteger(idx)) {
      state.addDocsFiles.splice(idx, 1);
      renderAddDocsFiles();
    }
  });

  $("add-docs-form").addEventListener("submit", (e) => {
    e.preventDefault();
    if (!state.addDocsClaimId || !state.addDocsFiles.length) {
      showError("add-docs-error", "Select at least one document to upload.");
      return;
    }
    const claimId = state.addDocsClaimId;
    const files = [...state.addDocsFiles];
    closeModal("add-docs-modal");
    const fd = new FormData();
    for (const f of files) {
      fd.append("files", f, f.name);
    }
    runBackgroundUpload(
      `Uploading ${files.length} document${files.length > 1 ? "s" : ""} to ${claimId}...`,
      () => api(`/api/claims/${encodeURIComponent(claimId)}/documents`, { method: "POST", body: fd }),
      `Documents added to ${claimId} and resubmitted for review.`
    );
  });

  // Reviewer Controls
  document.querySelectorAll(".kpi-card").forEach((card) => {
    card.addEventListener("click", () => {
      const kpi = card.dataset.kpi;
      if (kpi === "pending") {
        state.queueStatus = state.queueStatus === "pending" ? "all" : "pending";
        state.queueVerdict = "";
      } else {
        state.queueVerdict = state.queueVerdict === kpi ? "" : kpi;
        state.queueStatus = "all";
      }
      document.querySelectorAll("#queue-status-pills .filter-pill").forEach((p) => {
        p.classList.toggle("active", p.dataset.status === state.queueStatus);
      });
      renderReviewerQueue();
      notifyLiveContext();
    });
  });

  document.querySelectorAll("#queue-status-pills .filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.queueStatus = pill.dataset.status;
      document.querySelectorAll("#queue-status-pills .filter-pill").forEach((p) => {
        p.classList.toggle("active", p.dataset.status === state.queueStatus);
      });
      renderReviewerQueue();
      notifyLiveContext();
    });
  });

  let queueSearchNotifyTimer = null;
  $("queue-search").addEventListener("input", (e) => {
    state.queueSearch = e.target.value || "";
    renderReviewerQueue();
    clearTimeout(queueSearchNotifyTimer);
    queueSearchNotifyTimer = setTimeout(() => notifyLiveContext(), 400);
  });

  $("queue-clear-btn").addEventListener("click", () => {
    state.queueStatus = "all";
    state.queueVerdict = "";
    state.queueSearch = "";
    $("queue-search").value = "";
    document.querySelectorAll("#queue-status-pills .filter-pill").forEach((p) => {
      p.classList.toggle("active", p.dataset.status === "all");
    });
    renderReviewerQueue();
    notifyLiveContext();
  });

  $("refresh-queue-btn").addEventListener("click", loadReviewerQueue);

  $("queue-back-customers-btn").addEventListener("click", () => {
    state.selectedCustomer = null;
    renderReviewerQueue();
    notifyLiveContext();
  });

  $("queue-list").addEventListener("click", (e) => {
    const custRow = e.target.closest("[data-open-customer]");
    if (custRow) {
      state.selectedCustomer = {
        key: custRow.dataset.openCustomer,
        name: custRow.dataset.customerName,
      };
      renderReviewerQueue();
      notifyLiveContext();
      return;
    }
    const row = e.target.closest("[data-open-claim]");
    if (row) openClaimDetail(row.dataset.openClaim);
  });

  $("back-to-queue-btn").addEventListener("click", () => {
    state.activeClaim = null;
    $("reviewer-detail-view").classList.add("hidden");
    $("reviewer-queue-view").classList.remove("hidden");
    notifyLiveContext();
    loadReviewerQueue();
  });

  function triggerReportDownload(claimId) {
    if (!claimId) return;
    window.location.href = `/api/claims/${encodeURIComponent(claimId)}/report`;
  }

  $("download-report-btn").addEventListener("click", () => {
    if (state.activeClaim) triggerReportDownload(state.activeClaim.claim_id);
  });

  $("doc-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".doc-tab");
    if (btn && state.activeClaim) {
      showClaimDocument(state.activeClaim, btn.dataset.docKey);
    }
  });

  $("authenticity-alert-box").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-jump-doc]");
    if (btn && state.activeClaim) {
      showClaimDocument(state.activeClaim, btn.dataset.jumpDoc);
    }
  });

  $("rules-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-jump-doc]");
    if (btn && state.activeClaim) {
      showClaimDocument(state.activeClaim, btn.dataset.jumpDoc);
    }
  });

  function applyAuditQty(itemId, newQty) {
    if (!state.activeClaim) return;
    const item = state.auditItems.find((it) => it.id === itemId);
    if (!item || item.billedQty == null) return;
    let val = Number(newQty);
    if (!Number.isFinite(val) || val < 0) val = 0;
    if (val > item.billedQty) val = item.billedQty;
    item.approvedQty = val;
    item.included = val > 0;
    renderAuditTable(state.activeClaim, false);
    recalcAdjustedPayout(state.activeClaim);
    notifyLiveAuditUpdate({ matched_item: item.desc });
  }

  $("line-items-wrap").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-jump-doc]");
    if (btn && state.activeClaim) {
      showClaimDocument(state.activeClaim, btn.dataset.jumpDoc);
      return;
    }
    const stepBtn = e.target.closest("[data-qty-step]");
    if (stepBtn && state.activeClaim) {
      const id = stepBtn.dataset.qtyId;
      const item = state.auditItems.find((it) => it.id === id);
      if (item) applyAuditQty(id, (item.approvedQty ?? item.billedQty ?? 0) + Number(stepBtn.dataset.qtyStep));
      return;
    }
    const capBtn = e.target.closest("[data-match-rx]");
    if (capBtn && state.activeClaim) {
      const id = capBtn.dataset.matchRx;
      const item = state.auditItems.find((it) => it.id === id);
      if (item && item.rxQty != null) applyAuditQty(id, item.rxQty);
    }
  });

  $("line-items-wrap").addEventListener("change", (e) => {
    if (!state.activeClaim) return;
    const curr = state.activeClaim.payout?.currency || "";

    const cb = e.target.closest("[data-audit-id]");
    if (cb) {
      const item = state.auditItems.find((it) => it.id === cb.dataset.auditId);
      if (!item) return;
      item.included = cb.checked;
      if (item.included && item.approvedQty === 0 && item.billedQty != null) {
        item.approvedQty = item.rxQty != null ? Math.min(item.rxQty, item.billedQty) : item.billedQty;
      }
      renderAuditTable(state.activeClaim, false);
      recalcAdjustedPayout(state.activeClaim);
      notifyLiveAuditUpdate({ matched_item: item.desc });
      return;
    }

    const qInput = e.target.closest("[data-audit-qty]");
    if (qInput) {
      applyAuditQty(qInput.dataset.auditQty, qInput.value);
    }
  });

  $("reset-payout-btn").addEventListener("click", () => {
    if (!state.activeClaim) return;
    state.auditItems.forEach((it) => {
      it.included = it.defaultIncluded;
      it.approvedQty = it.defaultApprovedQty;
    });
    state.adjustedPayout = null;
    renderPayoutGrid(state.activeClaim, null);
    renderAuditTable(state.activeClaim, false);
    notifyLiveAuditUpdate({ reset_all: true });
  });

  $("approve-btn").addEventListener("click", () => saveDecision("Approved", ""));
  $("needs-info-btn").addEventListener("click", () => openDecisionModal("Request More Info"));
  $("reject-btn").addEventListener("click", () => openDecisionModal("Rejected"));

  $("decision-modal-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.pendingDecisionVerdict) return;
    const ok = await saveDecision(state.pendingDecisionVerdict, $("decision-note").value);
    if (ok) {
      state.pendingDecisionVerdict = null;
      closeModal("decision-modal");
    }
  });

  // Boot
  (async function init() {
    try {
      state.user = await api("/api/auth/me");
    } catch {
      state.user = null;
    }
    renderSession();
  })();
})();
