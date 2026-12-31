(() => {
  "use strict";

  const PAGE_SIZE = 10;
  const POLL_INTERVAL_MS = 1500;
  const HEALTH_INTERVAL_MS = 15000;
  const TERMINAL_STATUSES = new Set(["completed", "timeout", "max_steps", "error"]);
  const IMAGE_EXT_RE = /\.(png|jpe?g|webp)$/i;

  const STATUS_LABELS = {
    running: "运行中",
    completed: "已完成",
    timeout: "超时",
    max_steps: "步数耗尽",
    error: "错误",
  };

  const state = {
    selectedRunId: null,
    currentRecord: null,
    offset: 0,
    total: 0,
    pollTimer: null,
    healthTimer: null,
  };

  const el = {
    healthBadge: document.getElementById("health-badge"),
    healthText: document.getElementById("health-text"),
    refreshHealthBtn: document.getElementById("refresh-health-btn"),

    runForm: document.getElementById("run-form"),
    taskInput: document.getElementById("task-input"),
    maxStepsInput: document.getElementById("max-steps-input"),
    timeoutInput: document.getElementById("timeout-input"),
    cellTimeoutInput: document.getElementById("cell-timeout-input"),
    visionInput: document.getElementById("vision-input"),
    formAlert: document.getElementById("form-alert"),
    submitBtn: document.getElementById("submit-btn"),

    pollingIndicator: document.getElementById("polling-indicator"),
    detailEmpty: document.getElementById("detail-empty"),
    detailContent: document.getElementById("detail-content"),
    detailRunId: document.getElementById("detail-run-id"),
    copyRunIdBtn: document.getElementById("copy-run-id-btn"),
    detailStatus: document.getElementById("detail-status"),
    detailTimestamps: document.getElementById("detail-timestamps"),
    detailTask: document.getElementById("detail-task"),

    kpiSteps: document.getElementById("kpi-steps"),
    kpiDuration: document.getElementById("kpi-duration"),
    kpiUsage: document.getElementById("kpi-usage"),
    kpiUsageSub: document.getElementById("kpi-usage-sub"),
    kpiCost: document.getElementById("kpi-cost"),

    detailErrorBox: document.getElementById("detail-error-box"),
    detailError: document.getElementById("detail-error"),
    detailOutput: document.getElementById("detail-output"),
    copyOutputBtn: document.getElementById("copy-output-btn"),
    detailPartialBox: document.getElementById("detail-partial-box"),
    detailPartial: document.getElementById("detail-partial"),
    detailFilesEmpty: document.getElementById("detail-files-empty"),
    detailFilesList: document.getElementById("detail-files-list"),

    historyTotal: document.getElementById("history-total"),
    refreshHistoryBtn: document.getElementById("refresh-history-btn"),
    historyEmpty: document.getElementById("history-empty"),
    historyTableWrap: document.getElementById("history-table-wrap"),
    historyTbody: document.getElementById("history-tbody"),
    prevPageBtn: document.getElementById("prev-page-btn"),
    pageInfo: document.getElementById("page-info"),
    nextPageBtn: document.getElementById("next-page-btn"),

    imageModal: document.getElementById("image-modal"),
    imageModalTitle: document.getElementById("image-modal-title"),
    imageModalImg: document.getElementById("image-modal-img"),
    imageModalDownload: document.getElementById("image-modal-download"),
  };

  function encodeFilePath(relPath) {
    return String(relPath)
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
  }

  function formatDuration(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "-";
    if (seconds < 60) return `${seconds.toFixed(1)}s`;
    const mins = Math.floor(seconds / 60);
    const rem = (seconds % 60).toFixed(0).padStart(2, "0");
    return `${mins}m ${rem}s`;
  }

  function formatCost(cost) {
    if (typeof cost !== "number" || !Number.isFinite(cost)) return "-";
    if (cost === 0) return "$0.00";
    if (cost < 0.0001) return `$${cost.toFixed(6)}`;
    return `$${cost.toFixed(4)}`;
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !Number.isFinite(bytes)) return "-";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function formatTime(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function formatOutput(value) {
    if (value === null || value === undefined) return "(无输出)";
    if (typeof value === "string") return value;
    try {
      return JSON.stringify(value, null, 2);
    } catch {
      return String(value);
    }
  }

  function applyStatusBadge(node, status) {
    const safeStatus = STATUS_LABELS[status] ? status : "error";
    node.className = `status-badge status-${safeStatus}`;
    node.textContent = STATUS_LABELS[status] || status || "未知";
  }

  function showFormError(message) {
    if (!message) {
      el.formAlert.hidden = true;
      el.formAlert.textContent = "";
      return;
    }
    el.formAlert.textContent = message;
    el.formAlert.hidden = false;
  }

  async function extractErrorMessage(resp) {
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") return data.detail;
      if (Array.isArray(data.detail)) {
        return data.detail
          .map((item) => {
            const loc = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
            return loc ? `${loc}: ${item.msg}` : item.msg;
          })
          .join("；");
      }
      return JSON.stringify(data);
    } catch {
      return `HTTP ${resp.status}`;
    }
  }

  async function copyText(text, button, defaultLabel) {
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "已复制";
    } catch {
      button.textContent = "复制失败";
    }
    window.setTimeout(() => {
      button.textContent = defaultLabel;
    }, 1200);
  }

  function stopPolling() {
    if (state.pollTimer !== null) {
      window.clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    el.pollingIndicator.hidden = true;
  }

  async function fetchHealth() {
    try {
      const resp = await fetch("/health", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      const alive = Boolean(data.browser_alive);
      el.healthBadge.className = `health-badge ${alive ? "is-ok" : "is-degraded"}`;
      const label = alive ? "Chromium 就绪" : "Chromium 不可用";
      el.healthText.textContent = `${label} · 并发 ${data.active_runs}/${data.max_concurrency}`;
    } catch {
      el.healthBadge.className = "health-badge is-offline";
      el.healthText.textContent = "服务不可达";
    }
  }

  function renderRecord(record) {
    state.currentRecord = record;
    el.detailEmpty.hidden = true;
    el.detailContent.hidden = false;

    el.detailRunId.textContent = record.run_id;
    applyStatusBadge(el.detailStatus, record.status);

    const tsParts = [`创建于 ${formatTime(record.created_at)}`];
    if (record.finished_at) {
      tsParts.push(`完成于 ${formatTime(record.finished_at)}`);
    }
    el.detailTimestamps.textContent = tsParts.join(" · ");
    el.detailTask.textContent = record.task;

    el.kpiSteps.textContent = String(record.steps ?? 0);
    el.kpiDuration.textContent = formatDuration(record.duration_s);

    const usage = record.usage || {};
    const inTok = Number(usage.input_tokens || 0);
    const outTok = Number(usage.output_tokens || 0);
    const reqs = Number(usage.requests || 0);
    el.kpiUsage.textContent = (inTok + outTok).toLocaleString("en-US");
    el.kpiUsageSub.textContent = `in ${inTok} / out ${outTok} · ${reqs} req`;
    el.kpiCost.textContent = formatCost(record.cost);

    if (record.error) {
      el.detailError.textContent = record.error;
      el.detailErrorBox.hidden = false;
    } else {
      el.detailError.textContent = "";
      el.detailErrorBox.hidden = true;
    }

    el.detailOutput.textContent = formatOutput(record.output);

    if (record.partial !== null && record.partial !== undefined) {
      el.detailPartial.textContent = formatOutput(record.partial);
      el.detailPartialBox.hidden = false;
    } else {
      el.detailPartial.textContent = "";
      el.detailPartialBox.hidden = true;
      el.detailPartialBox.open = false;
    }
  }

  function openImageModal(filePath, url) {
    el.imageModalTitle.textContent = filePath;
    el.imageModalImg.src = url;
    el.imageModalDownload.href = url;
    el.imageModal.hidden = false;
  }

  function closeImageModal() {
    el.imageModal.hidden = true;
    el.imageModalImg.src = "";
  }

  function renderFiles(runId, files) {
    el.detailFilesList.textContent = "";
    if (!Array.isArray(files) || files.length === 0) {
      el.detailFilesEmpty.hidden = false;
      el.detailFilesList.hidden = true;
      return;
    }

    el.detailFilesEmpty.hidden = true;
    el.detailFilesList.hidden = false;

    for (const file of files) {
      const li = document.createElement("li");
      li.className = "file-item";

      const info = document.createElement("div");
      info.className = "file-info";

      const pathEl = document.createElement("span");
      pathEl.className = "file-path";
      pathEl.textContent = file.path;
      pathEl.title = file.path;

      const metaEl = document.createElement("span");
      metaEl.className = "file-meta";
      metaEl.textContent = `${formatBytes(file.size)} · ${formatTime(file.modified_at)}`;

      info.append(pathEl, metaEl);

      const actions = document.createElement("div");
      actions.className = "file-actions";

      const fileUrl = `/runs/${encodeURIComponent(runId)}/files/${encodeFilePath(file.path)}`;

      if (IMAGE_EXT_RE.test(file.path)) {
        const previewBtn = document.createElement("button");
        previewBtn.type = "button";
        previewBtn.className = "btn btn-ghost btn-xs";
        previewBtn.textContent = "预览";
        previewBtn.addEventListener("click", () => openImageModal(file.path, fileUrl));
        actions.appendChild(previewBtn);
      }

      const downloadLink = document.createElement("a");
      downloadLink.className = "btn btn-ghost btn-xs";
      downloadLink.href = fileUrl;
      downloadLink.textContent = "下载";
      downloadLink.setAttribute("download", "");
      actions.appendChild(downloadLink);

      li.append(info, actions);
      el.detailFilesList.appendChild(li);
    }
  }

  async function fetchFiles(runId) {
    try {
      const resp = await fetch(`/runs/${encodeURIComponent(runId)}/files`, { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      if (state.selectedRunId === runId) {
        renderFiles(runId, data.files);
      }
    } catch {
      // Transient file list errors will be retried on next selection/poll.
    }
  }

  function highlightSelectedRow() {
    const rows = el.historyTbody.querySelectorAll("tr[data-run-id]");
    for (const row of rows) {
      row.classList.toggle("is-selected", row.dataset.runId === state.selectedRunId);
    }
  }

  async function pollRun(runId) {
    stopPolling();
    el.pollingIndicator.hidden = false;

    const tick = async () => {
      if (state.selectedRunId !== runId) {
        stopPolling();
        return;
      }
      try {
        const resp = await fetch(`/runs/${encodeURIComponent(runId)}`, { cache: "no-store" });
        if (!resp.ok) {
          stopPolling();
          return;
        }
        const record = await resp.json();
        if (state.selectedRunId !== runId) return;

        renderRecord(record);

        if (TERMINAL_STATUSES.has(record.status)) {
          stopPolling();
          await Promise.all([fetchFiles(runId), loadHistory(state.offset), fetchHealth()]);
          return;
        }
      } catch {
        // Keep polling on transient network blips.
      }
      if (state.selectedRunId === runId) {
        state.pollTimer = window.setTimeout(tick, POLL_INTERVAL_MS);
      }
    };

    state.pollTimer = window.setTimeout(tick, POLL_INTERVAL_MS);
  }

  async function selectRun(runId) {
    state.selectedRunId = runId;
    stopPolling();
    highlightSelectedRow();

    try {
      const resp = await fetch(`/runs/${encodeURIComponent(runId)}`, { cache: "no-store" });
      if (!resp.ok) {
        showFormError(`无法加载任务 ${runId}：${await extractErrorMessage(resp)}`);
        return;
      }
      const record = await resp.json();
      if (state.selectedRunId !== runId) return;

      renderRecord(record);
      await fetchFiles(runId);

      if (!TERMINAL_STATUSES.has(record.status)) {
        pollRun(runId);
      }
    } catch {
      showFormError("加载任务详情失败，请检查服务是否正常运行。");
    }
  }

  function clearDetail() {
    state.selectedRunId = null;
    state.currentRecord = null;
    stopPolling();
    highlightSelectedRow();
    el.detailContent.hidden = true;
    el.detailEmpty.hidden = false;
    el.detailFilesList.textContent = "";
    el.detailFilesList.hidden = true;
    el.detailFilesEmpty.hidden = false;
  }

  async function deleteRun(runId, button) {
    if (!window.confirm("确认删除该条运行记录及其工作区文件？此操作不可撤销。")) {
      return;
    }

    button.disabled = true;
    const prevLabel = button.textContent;
    button.textContent = "删除中...";
    showFormError("");

    try {
      const resp = await fetch(`/runs/${encodeURIComponent(runId)}`, { method: "DELETE" });
      if (!resp.ok) {
        const detail = await extractErrorMessage(resp);
        showFormError(`删除失败 (HTTP ${resp.status})：${detail}`);
        button.disabled = false;
        button.textContent = prevLabel;
        return;
      }

      if (state.selectedRunId === runId) {
        clearDetail();
      }
      const nextOffset =
        state.offset > 0 && state.offset >= state.total - 1
          ? Math.max(0, state.offset - PAGE_SIZE)
          : state.offset;
      await loadHistory(nextOffset);
    } catch {
      showFormError("删除请求失败，请确认服务正在运行。");
      button.disabled = false;
      button.textContent = prevLabel;
    }
  }

  function renderHistory(data) {
    const runs = Array.isArray(data.runs) ? data.runs : [];
    state.total = Number(data.total || 0);
    el.historyTotal.textContent = String(state.total);

    el.historyTbody.textContent = "";
    if (runs.length === 0) {
      el.historyEmpty.hidden = false;
      el.historyTableWrap.hidden = true;
    } else {
      el.historyEmpty.hidden = true;
      el.historyTableWrap.hidden = false;

      for (const run of runs) {
        const tr = document.createElement("tr");
        tr.className = "history-row";
        tr.dataset.runId = run.run_id;
        if (run.run_id === state.selectedRunId) {
          tr.classList.add("is-selected");
        }
        tr.addEventListener("click", () => selectRun(run.run_id));

        const statusTd = document.createElement("td");
        const badge = document.createElement("span");
        applyStatusBadge(badge, run.status);
        statusTd.appendChild(badge);

        const taskTd = document.createElement("td");
        taskTd.className = "cell-task";
        taskTd.textContent = run.task;
        taskTd.title = run.task;

        const stepsTd = document.createElement("td");
        stepsTd.className = "cell-mono";
        stepsTd.textContent = String(run.steps ?? 0);

        const durTd = document.createElement("td");
        durTd.className = "cell-mono";
        durTd.textContent = formatDuration(run.duration_s);

        const costTd = document.createElement("td");
        costTd.className = "cell-mono";
        costTd.textContent = formatCost(run.cost);

        const timeTd = document.createElement("td");
        timeTd.className = "cell-mono";
        timeTd.textContent = formatTime(run.created_at);

        const actionsTd = document.createElement("td");
        actionsTd.className = "cell-actions";
        const deleteBtn = document.createElement("button");
        deleteBtn.type = "button";
        deleteBtn.className = "btn btn-danger-ghost btn-xs";
        deleteBtn.textContent = "删除";
        if (!TERMINAL_STATUSES.has(run.status)) {
          deleteBtn.disabled = true;
          deleteBtn.title = "运行中的任务不可删除";
        }
        deleteBtn.addEventListener("click", (event) => {
          event.stopPropagation();
          deleteRun(run.run_id, deleteBtn);
        });
        actionsTd.appendChild(deleteBtn);

        tr.append(statusTd, taskTd, stepsTd, durTd, costTd, timeTd, actionsTd);
        el.historyTbody.appendChild(tr);
      }
    }

    const totalPages = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
    const currentPage = Math.min(totalPages, Math.floor(state.offset / PAGE_SIZE) + 1);
    el.pageInfo.textContent = `${currentPage} / ${totalPages}`;
    el.prevPageBtn.disabled = state.offset <= 0;
    el.nextPageBtn.disabled = state.offset + PAGE_SIZE >= state.total;
  }

  async function loadHistory(offset) {
    state.offset = Math.max(0, offset);
    try {
      const resp = await fetch(`/runs?limit=${PAGE_SIZE}&offset=${state.offset}`, {
        cache: "no-store",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (
        Array.isArray(data.runs) &&
        data.runs.length === 0 &&
        state.offset > 0 &&
        Number(data.total || 0) > 0
      ) {
        await loadHistory(Math.max(0, state.offset - PAGE_SIZE));
        return;
      }
      renderHistory(data);
    } catch {
      // Leave current table untouched if refresh fails.
    }
  }

  async function submitRun(event) {
    event.preventDefault();
    showFormError("");

    const task = el.taskInput.value.trim();
    if (!task) {
      showFormError("任务描述不能为空。");
      el.taskInput.focus();
      return;
    }

    const payload = {
      task,
      max_steps: Number(el.maxStepsInput.value),
      timeout: Number(el.timeoutInput.value),
      cell_timeout: Number(el.cellTimeoutInput.value),
      vision: el.visionInput.checked,
    };

    el.submitBtn.disabled = true;
    el.submitBtn.textContent = "提交中...";
    try {
      const resp = await fetch("/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (resp.status === 429) {
        const detail = await extractErrorMessage(resp);
        showFormError(`并发已满 (429)：${detail}`);
        await fetchHealth();
        return;
      }

      if (resp.status === 422) {
        const detail = await extractErrorMessage(resp);
        showFormError(`参数校验失败 (422)：${detail}`);
        return;
      }

      if (!resp.ok) {
        const detail = await extractErrorMessage(resp);
        showFormError(`提交失败 (HTTP ${resp.status})：${detail}`);
        return;
      }

      const created = await resp.json();
      await loadHistory(0);
      await Promise.all([selectRun(created.run_id), fetchHealth()]);
    } catch {
      showFormError("网络请求失败，请确认服务正在运行。");
    } finally {
      el.submitBtn.disabled = false;
      el.submitBtn.textContent = "提交任务";
    }
  }

  function bindEvents() {
    el.runForm.addEventListener("submit", submitRun);
    el.refreshHealthBtn.addEventListener("click", fetchHealth);
    el.refreshHistoryBtn.addEventListener("click", () => loadHistory(state.offset));

    el.prevPageBtn.addEventListener("click", () => {
      loadHistory(Math.max(0, state.offset - PAGE_SIZE));
    });
    el.nextPageBtn.addEventListener("click", () => {
      if (state.offset + PAGE_SIZE < state.total) {
        loadHistory(state.offset + PAGE_SIZE);
      }
    });

    el.copyRunIdBtn.addEventListener("click", () => {
      if (state.selectedRunId) {
        copyText(state.selectedRunId, el.copyRunIdBtn, "复制");
      }
    });

    el.copyOutputBtn.addEventListener("click", () => {
      copyText(el.detailOutput.textContent || "", el.copyOutputBtn, "复制输出");
    });

    for (const chip of document.querySelectorAll("[data-example]")) {
      chip.addEventListener("click", () => {
        el.taskInput.value = chip.dataset.example || "";
        el.taskInput.focus();
        showFormError("");
      });
    }

    el.imageModal.addEventListener("click", (event) => {
      if (event.target instanceof HTMLElement && event.target.dataset.closeModal === "true") {
        closeImageModal();
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !el.imageModal.hidden) {
        closeImageModal();
      }
    });
  }

  function init() {
    bindEvents();
    fetchHealth();
    loadHistory(0);
    state.healthTimer = window.setInterval(fetchHealth, HEALTH_INTERVAL_MS);
  }

  init();
})();
