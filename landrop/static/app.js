(() => {
  "use strict";

  const TOKEN_STORAGE_KEY = "landrop_token";
  const THEME_STORAGE_KEY = "landrop_theme";
  const FILE_VIEW_STORAGE_KEY = "landrop_file_view";
  const MAX_CLIPBOARD_BYTES = 1048576;
  const MAX_CONCURRENT_UPLOADS = 2;
  const SSE_FALLBACK_ERRORS = 2;
  const POLL_INTERVAL_MS = 3000;
  const SSE_RECOVERY_RETRY_MS = 15000;
  const TEXT_PREVIEW_MAX_BYTES = 512 * 1024;
  const PREVIEW_IMAGE_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif"]);
  const PREVIEW_TEXT_EXTS = new Set([".md", ".txt", ".json", ".py", ".log", ".csv"]);
  const URL_PATTERN = new RegExp(
    "https?" + "://[^\\s<>\"'\\`，。；：！？、（）【】「」《》]+",
    "gi"
  );

  const authSection = document.getElementById("auth-section");
  const authForm = document.getElementById("auth-form");
  const authMessage = document.getElementById("auth-message");
  const tokenInput = document.getElementById("token-input");
  const toggleTokenBtn = document.getElementById("toggle-token-btn");
  const authSubmitBtn = document.getElementById("auth-submit-btn");

  const workspaceSection = document.getElementById("workspace-section");
  const connectionBadge = document.getElementById("connection-badge");
  const readOnlyBadge = document.getElementById("read-only-badge");
  const syncBadge = document.getElementById("sync-badge");
  const themeToggleBtn = document.getElementById("theme-toggle-btn");
  const changeTokenBtn = document.getElementById("change-token-btn");

  const qrToggleBtn = document.getElementById("qr-toggle-btn");
  const qrBody = document.getElementById("qr-body");
  const qrImage = document.getElementById("qr-image");
  const qrError = document.getElementById("qr-error");
  const qrIpBadge = document.getElementById("qr-ip-badge");
  const qrIpSelect = document.getElementById("qr-ip-select");
  const qrAccessUrl = document.getElementById("qr-access-url");
  const copyUrlBtn = document.getElementById("copy-url-btn");

  const uploadCard = document.getElementById("upload-card");
  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  const selectFilesBtn = document.getElementById("select-files-btn");
  const uploadQueueSection = document.getElementById("upload-queue-section");
  const uploadQueue = document.getElementById("upload-queue");
  const clearCompletedBtn = document.getElementById("clear-completed-btn");

  const fileCount = document.getElementById("file-count");
  const storageStatsEl = document.getElementById("storage-stats");
  const viewListBtn = document.getElementById("view-list-btn");
  const viewGridBtn = document.getElementById("view-grid-btn");
  const refreshFilesBtn = document.getElementById("refresh-files-btn");
  const fileSearchInput = document.getElementById("file-search-input");
  const fileSortSelect = document.getElementById("file-sort-select");
  const selectAllFilesCheckbox = document.getElementById("select-all-files");
  const invertSelectionBtn = document.getElementById("invert-selection-btn");
  const selectedCountLabel = document.getElementById("selected-count-label");
  const batchDeleteBtn = document.getElementById("batch-delete-btn");
  const downloadZipBtn = document.getElementById("download-zip-btn");
  const filesEmptyState = document.getElementById("files-empty-state");
  const fileList = document.getElementById("file-list");

  const previewModal = document.getElementById("preview-modal");
  const previewModalTitle = document.getElementById("preview-modal-title");
  const previewModalMeta = document.getElementById("preview-modal-meta");
  const previewCopyBtn = document.getElementById("preview-copy-btn");
  const previewDownloadLink = document.getElementById("preview-download-link");
  const previewCloseBtn = document.getElementById("preview-close-btn");
  const previewNotice = document.getElementById("preview-notice");
  const previewLoading = document.getElementById("preview-loading");
  const previewError = document.getElementById("preview-error");
  const previewImageWrap = document.getElementById("preview-image-wrap");
  const previewImage = document.getElementById("preview-image");
  const previewText = document.getElementById("preview-text");

  const renameModal = document.getElementById("rename-modal");
  const renameModalMeta = document.getElementById("rename-modal-meta");
  const renameCloseBtn = document.getElementById("rename-close-btn");
  const renameForm = document.getElementById("rename-form");
  const renameInput = document.getElementById("rename-input");
  const renameError = document.getElementById("rename-error");
  const renameCancelBtn = document.getElementById("rename-cancel-btn");
  const renameSubmitBtn = document.getElementById("rename-submit-btn");

  const composerCard = document.getElementById("composer-card");
  const clipboardInput = document.getElementById("clipboard-input");
  const byteCounter = document.getElementById("byte-counter");
  const clearInputBtn = document.getElementById("clear-input-btn");
  const sendBtn = document.getElementById("send-btn");

  const historyCount = document.getElementById("history-count");
  const clearClipboardBtn = document.getElementById("clear-clipboard-btn");
  const refreshBtn = document.getElementById("refresh-btn");
  const emptyState = document.getElementById("empty-state");
  const clipboardList = document.getElementById("clipboard-list");
  const toastEl = document.getElementById("toast");

  const encoder = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;
  let currentToken = "";
  let currentAccessUrl = "";
  let currentServerPort = 0;
  let availableLanIps = [];
  let selectedLanIp = "";
  let qrCollapsed = false;
  let qrToggleManual = false;
  let toastTimer = null;
  let dragDepth = 0;

  let eventSource = null;
  let pollTimer = null;
  let sseRetryTimer = null;
  let sseErrorCount = 0;
  let lastKnownSyncVersion = 0;
  let pollTickInFlight = false;
  let serverInstance = "";
  let needsResync = false;

  const pendingQueue = [];
  let activeUploadCount = 0;
  const transferTasks = new Set();

  let allFiles = [];
  let fileSearchQuery = "";
  let fileSortMode = "newest";
  let fileViewMode = "list";
  const selectedFileNames = new Set();
  let zipDownloading = false;
  let batchDeleting = false;
  let clearingClipboard = false;

  let previewAbortController = null;
  let previewCurrentText = "";
  let previewReturnFocusEl = null;

  let latestDiskFreeBytes = null;
  let renameSourceName = "";
  let renameReturnFocusEl = null;
  let renamingFile = false;
  let isReadOnly = false;
  let currentClipboardItems = [];
  const fileSha256Cache = new Map();

  function utf8ByteLength(text) {
    if (encoder) {
      return encoder.encode(text).length;
    }
    return unescape(encodeURIComponent(text)).length;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) {
      return "0 B";
    }
    if (bytes < 1024) {
      return `${bytes} B`;
    }
    if (bytes < 1024 * 1024) {
      return `${(bytes / 1024).toFixed(1)} KiB`;
    }
    if (bytes < 1024 * 1024 * 1024) {
      return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
    }
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
  }

  function formatSpeed(bytesPerSec) {
    if (!Number.isFinite(bytesPerSec) || bytesPerSec <= 0) {
      return "0.0 KB/s";
    }
    if (bytesPerSec < 1024 * 1024) {
      return `${(bytesPerSec / 1024).toFixed(1)} KB/s`;
    }
    return `${(bytesPerSec / (1024 * 1024)).toFixed(2)} MB/s`;
  }

  function formatTimestamp(isoString) {
    const date = new Date(isoString);
    if (Number.isNaN(date.getTime())) {
      return isoString || "";
    }
    return date.toLocaleString();
  }

  function formatScreenshotTimestamp(date = new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    return (
      `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-` +
      `${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
    );
  }

  function inferFileExtension(rawName, mimeType) {
    const dotIndex = rawName.lastIndexOf(".");
    if (dotIndex > 0 && dotIndex < rawName.length - 1) {
      const ext = rawName.slice(dotIndex + 1).toLowerCase();
      if (/^[a-z0-9]+$/.test(ext)) {
        return ext === "jpeg" ? "jpg" : ext;
      }
    }
    const mimeMap = {
      "image/png": "png",
      "image/jpeg": "jpg",
      "image/webp": "webp",
      "image/gif": "gif",
      "image/bmp": "bmp",
      "image/svg+xml": "svg",
      "text/plain": "txt",
      "application/pdf": "pdf",
    };
    const normalizedMime = (mimeType || "").toLowerCase().split(";")[0].trim();
    if (mimeMap[normalizedMime]) {
      return mimeMap[normalizedMime];
    }
    if (normalizedMime.startsWith("image/")) {
      return "png";
    }
    return "bin";
  }

  function resolvePastedFilename(file, index, total) {
    const rawName = (file.name || "").trim();
    const isGeneric =
      !rawName ||
      /^(image|blob|clipboard|pasted)(\.[a-z0-9]+)?$/i.test(rawName);
    if (!isGeneric) {
      return rawName;
    }
    const ext = inferFileExtension(rawName, file.type);
    const stamp = formatScreenshotTimestamp(new Date());
    const suffix = total > 1 ? `-${index + 1}` : "";
    return `screenshot-${stamp}${suffix}.${ext}`;
  }

  function showToast(message, isError = false) {
    if (toastTimer) {
      window.clearTimeout(toastTimer);
    }
    toastEl.textContent = message;
    toastEl.classList.toggle("toast-error", isError);
    toastEl.classList.remove("hidden");
    toastTimer = window.setTimeout(() => {
      toastEl.classList.add("hidden");
    }, 2600);
  }

  function updateByteCounter() {
    const bytes = utf8ByteLength(clipboardInput.value);
    byteCounter.textContent = `${formatBytes(bytes)} / 1.00 MiB`;
    byteCounter.classList.toggle("over-limit", bytes > MAX_CLIPBOARD_BYTES);
  }

  function loadStoredToken() {
    try {
      return window.localStorage.getItem(TOKEN_STORAGE_KEY) || "";
    } catch (_err) {
      return "";
    }
  }

  function getSystemTheme() {
    if (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches
    ) {
      return "dark";
    }
    return "light";
  }

  function loadStoredTheme() {
    try {
      const value = window.localStorage.getItem(THEME_STORAGE_KEY);
      return value === "dark" || value === "light" ? value : "";
    } catch (_err) {
      return "";
    }
  }

  function saveTheme(theme) {
    try {
      if (theme === "dark" || theme === "light") {
        window.localStorage.setItem(THEME_STORAGE_KEY, theme);
      } else {
        window.localStorage.removeItem(THEME_STORAGE_KEY);
      }
    } catch (_err) {
      // Ignore storage errors in restricted browsing modes.
    }
  }

  function applyTheme(theme) {
    if (theme === "dark" || theme === "light") {
      document.documentElement.setAttribute("data-theme", theme);
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    const effective = theme || getSystemTheme();
    themeToggleBtn.textContent = effective === "dark" ? "浅色模式" : "深色模式";
    themeToggleBtn.setAttribute(
      "aria-label",
      effective === "dark" ? "切换为浅色主题" : "切换为深色主题"
    );
  }

  function initTheme() {
    applyTheme(loadStoredTheme());
    if (typeof window.matchMedia === "function") {
      const mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
      const handleSystemThemeChange = () => {
        if (!loadStoredTheme()) {
          applyTheme("");
        }
      };
      if (typeof mediaQuery.addEventListener === "function") {
        mediaQuery.addEventListener("change", handleSystemThemeChange);
      } else if (typeof mediaQuery.addListener === "function") {
        mediaQuery.addListener(handleSystemThemeChange);
      }
    }
  }

  function loadStoredFileView() {
    try {
      const value = window.localStorage.getItem(FILE_VIEW_STORAGE_KEY);
      return value === "grid" || value === "list" ? value : "list";
    } catch (_err) {
      return "list";
    }
  }

  function saveFileView(mode) {
    try {
      if (mode === "grid" || mode === "list") {
        window.localStorage.setItem(FILE_VIEW_STORAGE_KEY, mode);
      }
    } catch (_err) {
      // Ignore storage errors in restricted browsing modes.
    }
  }

  function applyFileViewMode(mode, shouldRender = true) {
    fileViewMode = mode === "grid" ? "grid" : "list";
    const isGrid = fileViewMode === "grid";
    fileList.classList.toggle("is-grid", isGrid);
    viewListBtn.classList.toggle("is-active", !isGrid);
    viewListBtn.setAttribute("aria-pressed", isGrid ? "false" : "true");
    viewGridBtn.classList.toggle("is-active", isGrid);
    viewGridBtn.setAttribute("aria-pressed", isGrid ? "true" : "false");
    if (shouldRender) {
      renderFilteredFiles();
    }
  }

  function saveToken(token, remember = false) {
    currentToken = token;
    try {
      if (token && remember) {
        window.localStorage.setItem(TOKEN_STORAGE_KEY, token);
      } else {
        window.localStorage.removeItem(TOKEN_STORAGE_KEY);
      }
    } catch (_err) {
      // Ignore storage errors in restricted private browsing modes.
    }
  }

  function extractUrlToken() {
    const params = new URLSearchParams(window.location.search);
    const urlToken = params.get("token");
    if (urlToken) {
      saveToken(urlToken);
      params.delete("token");
      const remaining = params.toString();
      const nextUrl =
        window.location.pathname +
        (remaining ? `?${remaining}` : "") +
        window.location.hash;
      try {
        window.history.replaceState({}, document.title, nextUrl);
      } catch (_err) {
        // Ignore history errors on restricted contexts.
      }
      return urlToken;
    }
    currentToken = loadStoredToken();
    return currentToken;
  }

  function setQrCollapsed(collapsed) {
    qrCollapsed = Boolean(collapsed);
    qrBody.classList.toggle("hidden", qrCollapsed);
    qrToggleBtn.setAttribute("aria-expanded", qrCollapsed ? "false" : "true");
    qrToggleBtn.textContent = qrCollapsed ? "展开二维码" : "收起二维码";
  }

  function setSyncStatus(mode) {
    syncBadge.classList.remove("hidden", "status-connected", "status-warning", "status-polling");
    if (mode === "live") {
      syncBadge.textContent = "实时同步";
      syncBadge.classList.add("status-connected");
    } else if (mode === "reconnecting") {
      syncBadge.textContent = "重连中";
      syncBadge.classList.add("status-warning");
    } else if (mode === "polling") {
      syncBadge.textContent = "轮询同步";
      syncBadge.classList.add("status-polling");
    } else {
      syncBadge.classList.add("hidden");
    }
  }

  function closeEventSource() {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
  }

  function stopPolling() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    pollTickInFlight = false;
  }

  function clearSseRetryTimer() {
    if (sseRetryTimer !== null) {
      window.clearTimeout(sseRetryTimer);
      sseRetryTimer = null;
    }
  }

  function stopRealtimeSync() {
    closeEventSource();
    stopPolling();
    clearSseRetryTimer();
    sseErrorCount = 0;
    lastKnownSyncVersion = 0;
    needsResync = false;
    setSyncStatus("idle");
  }

  function updateStorageStatsDisplay(storageInfo = null) {
    if (storageInfo && typeof storageInfo === "object") {
      if (typeof storageInfo.disk_free_bytes === "number") {
        latestDiskFreeBytes = storageInfo.disk_free_bytes;
      }
    }
    const hasSnapshot = storageInfo && typeof storageInfo === "object";
    const count =
      hasSnapshot && typeof storageInfo.file_count === "number" && allFiles.length === 0
        ? storageInfo.file_count
        : allFiles.length;
    let totalBytes = 0;
    if (allFiles.length > 0 || !hasSnapshot || typeof storageInfo.total_bytes !== "number") {
      for (const fileMeta of allFiles) {
        totalBytes += Number(fileMeta.size) || 0;
      }
    } else {
      totalBytes = storageInfo.total_bytes;
    }
    const freeLabel =
      typeof latestDiskFreeBytes === "number" ? formatBytes(latestDiskFreeBytes) : "—";
    storageStatsEl.textContent =
      `${count} 个文件 · 共 ${formatBytes(totalBytes)} · 剩余空间 ${freeLabel}`;
  }

  function applyReadOnlyMode(readOnly) {
    isReadOnly = Boolean(readOnly);
    readOnlyBadge.classList.toggle("hidden", !isReadOnly);
    uploadCard.classList.toggle("hidden", isReadOnly);
    composerCard.classList.toggle("hidden", isReadOnly);
    batchDeleteBtn.classList.toggle("hidden", isReadOnly);
    clearClipboardBtn.classList.toggle("hidden", isReadOnly);
    if (isReadOnly) {
      closeRenameModal();
    }
    syncSelectionControls();
  }

  function showAuthGate(message) {
    stopRealtimeSync();
    cancelPendingUploadQueue();
    for (const task of transferTasks) {
      if (task.xhr) {
        task.xhr.abort();
      }
    }
    closePreviewModal();
    closeRenameModal();
    applyReadOnlyMode(false);
    fileSha256Cache.clear();
    currentClipboardItems = [];
    allFiles = [];
    latestDiskFreeBytes = null;
    selectedFileNames.clear();
    fileSearchQuery = "";
    fileSearchInput.value = "";
    fileSortMode = "newest";
    fileSortSelect.value = "newest";
    renderFilteredFiles();
    updateStorageStatsDisplay();
    renderClipboardItems([]);
    currentAccessUrl = "";
    currentServerPort = 0;
    availableLanIps = [];
    selectedLanIp = "";
    qrIpBadge.textContent = "";
    qrIpBadge.classList.add("hidden");
    qrIpSelect.replaceChildren();
    qrIpSelect.classList.add("hidden");
    qrAccessUrl.textContent = "";
    qrImage.removeAttribute("src");
    qrToggleManual = false;

    authMessage.textContent = message;
    authSection.classList.remove("hidden");
    workspaceSection.classList.add("hidden");
    changeTokenBtn.classList.add("hidden");
    connectionBadge.textContent = "未连接";
    connectionBadge.classList.remove("status-connected");
    connectionBadge.classList.add("status-disconnected");
    tokenInput.focus();
  }

  function buildLanAccessUrl(ip, port) {
    return `${window.location.protocol}//${ip}:${port}/?token=${encodeURIComponent(currentToken)}`;
  }

  function updateQrDisplay(preferredAccessUrl, defaultIp) {
    if (!selectedLanIp || !currentServerPort) {
      return;
    }
    if (preferredAccessUrl && selectedLanIp === defaultIp) {
      currentAccessUrl = preferredAccessUrl;
    } else {
      currentAccessUrl = buildLanAccessUrl(selectedLanIp, currentServerPort);
    }
    qrAccessUrl.textContent = currentAccessUrl;
    qrError.classList.add("hidden");
    qrImage.parentElement.classList.remove("hidden");
    qrImage.src =
      `/api/qr.svg?ip=${encodeURIComponent(selectedLanIp)}` +
      `&token=${encodeURIComponent(currentToken)}`;
  }

  function showWorkspace(info, startSync = true) {
    serverInstance = info.instance_id;
    saveToken(currentToken, info.random_token === false);
    authSection.classList.add("hidden");
    workspaceSection.classList.remove("hidden");
    changeTokenBtn.classList.remove("hidden");
    applyReadOnlyMode(Boolean(info.read_only));
    connectionBadge.textContent = `已连接 · ${info.lan_ip}:${info.port} (${info.hostname})`;
    connectionBadge.classList.remove("status-disconnected");
    connectionBadge.classList.add("status-connected");

    currentServerPort = info.port;
    const rawCandidateIps =
      Array.isArray(info.lan_ips) && info.lan_ips.length > 0
        ? info.lan_ips
        : [info.lan_ip];
    const seenIps = new Set();
    availableLanIps = [];
    for (const candidate of rawCandidateIps) {
      if (typeof candidate === "string" && candidate && !seenIps.has(candidate)) {
        seenIps.add(candidate);
        availableLanIps.push(candidate);
      }
    }
    if (!selectedLanIp || !seenIps.has(selectedLanIp)) {
      selectedLanIp = info.lan_ip || availableLanIps[0] || "";
    }

    if (availableLanIps.length > 1) {
      const optionFragment = document.createDocumentFragment();
      for (const ip of availableLanIps) {
        const option = document.createElement("option");
        option.value = ip;
        option.textContent = ip;
        optionFragment.appendChild(option);
      }
      qrIpSelect.replaceChildren(optionFragment);
      qrIpSelect.value = selectedLanIp;
      qrIpSelect.classList.remove("hidden");
      qrIpBadge.classList.add("hidden");
    } else {
      qrIpSelect.replaceChildren();
      qrIpSelect.classList.add("hidden");
      qrIpBadge.textContent = selectedLanIp;
      qrIpBadge.classList.remove("hidden");
    }

    updateQrDisplay(info.access_url, info.lan_ip);
    updateStorageStatsDisplay(info.storage);

    if (!qrToggleManual) {
      const isMobile =
        typeof window.matchMedia === "function" &&
        window.matchMedia("(max-width: 767px)").matches;
      setQrCollapsed(isMobile);
    }

    if (startSync) {
      startRealtimeSync(typeof info.sync_version === "number" ? info.sync_version : 0);
    }
  }

  function authenticatedRequest(path, initialHeaders = {}) {
    const headers = new Headers(initialHeaders);
    if (currentToken) {
      if (/^[\x21-\x7e]+$/.test(currentToken)) {
        headers.set("X-LanDrop-Token", currentToken);
      } else {
        path += (path.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(currentToken);
      }
    }
    return { url: path, headers };
  }

  async function apiRequest(path, options = {}) {
    const requestToken = currentToken;
    const { url, headers } = authenticatedRequest(path, options.headers);
    const response = await window.fetch(url, {
      ...options,
      headers,
      cache: "no-store",
    });

    let data = null;
    try {
      data = await response.json();
    } catch (_err) {
      data = null;
    }

    if (response.status === 401) {
      if (requestToken === currentToken) {
        saveToken("");
        showAuthGate("口令无效或已过期，请重新扫码或输入新的访问口令。");
      }
      const err = new Error("Unauthorized");
      err.status = 401;
      throw err;
    }

    if (response.status === 429) {
      const retryAfter = response.headers.get("Retry-After") || "60";
      const err = new Error(`鉴权失败次数过多，请 ${retryAfter} 秒后重试`);
      err.status = 429;
      throw err;
    }

    if (!response.ok) {
      const message = (data && data.error) || `请求失败 (${response.status})`;
      const err = new Error(message);
      err.status = response.status;
      throw err;
    }

    return data;
  }

  function fallbackCopyText(text) {
    const previousActive = document.activeElement;
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    textarea.style.opacity = "0";
    textarea.style.fontSize = "16px";
    document.body.appendChild(textarea);

    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);

    let copied = false;
    try {
      copied = document.execCommand("copy");
    } finally {
      document.body.removeChild(textarea);
      if (previousActive && typeof previousActive.focus === "function") {
        previousActive.focus({ preventScroll: true });
      }
    }
    return copied;
  }

  async function copyText(text, buttonEl) {
    let copied = false;
    if (
      navigator.clipboard &&
      window.isSecureContext &&
      typeof navigator.clipboard.writeText === "function"
    ) {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch (_err) {
        copied = false;
      }
    }

    if (!copied) {
      copied = fallbackCopyText(text);
    }

    if (copied) {
      const originalLabel = buttonEl.textContent;
      buttonEl.textContent = "已复制";
      window.setTimeout(() => {
        buttonEl.textContent = originalLabel;
      }, 1500);
      showToast("已复制到剪贴板");
    } else {
      showToast("复制失败，请长按文本手动复制", true);
    }
  }

  function updateQueueVisibility() {
    uploadQueueSection.classList.toggle("hidden", uploadQueue.children.length === 0);
  }

  function retryTransferTask(task) {
    if (isReadOnly) {
      showToast("当前处于只读模式，禁止上传文件", true);
      return;
    }
    if (!currentToken) {
      showToast("请先输入访问口令并连接服务端", true);
      return;
    }
    if (task.state !== "error" && task.state !== "canceled") {
      return;
    }
    task.state = "queued";
    task.xhr = null;
    task.statusEl.textContent = "排队中";
    task.statusEl.className = "upload-status status-queued";
    task.fillEl.style.width = "0%";
    task.fillEl.className = "progress-fill";
    task.metricsEl.textContent =
      `0% · 0 B / ${formatBytes(task.blob.size)} · 0.0 KB/s`;
    task.retryBtn.classList.add("hidden");
    task.retryBtn.disabled = false;
    task.actionBtn.disabled = false;
    task.actionBtn.textContent = "取消";
    pendingQueue.push(task);
    drainUploadQueue();
  }

  function createTransferCard(blob, uploadName) {
    const itemEl = document.createElement("article");
    itemEl.className = "upload-item";

    const topRow = document.createElement("div");
    topRow.className = "upload-item-top";

    const nameEl = document.createElement("span");
    nameEl.className = "upload-filename";
    nameEl.textContent = uploadName;

    const statusEl = document.createElement("span");
    statusEl.className = "upload-status status-queued";
    statusEl.textContent = "排队中";

    topRow.appendChild(nameEl);
    topRow.appendChild(statusEl);

    const trackEl = document.createElement("div");
    trackEl.className = "progress-track";
    const fillEl = document.createElement("div");
    fillEl.className = "progress-fill";
    trackEl.appendChild(fillEl);

    const bottomRow = document.createElement("div");
    bottomRow.className = "upload-item-bottom";

    const metricsEl = document.createElement("span");
    metricsEl.className = "upload-metrics";
    metricsEl.textContent = `0% · 0 B / ${formatBytes(blob.size)} · 0.0 KB/s`;

    const actionGroup = document.createElement("div");
    actionGroup.className = "upload-item-actions";

    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-primary btn-sm hidden";
    retryBtn.textContent = "重试";

    const actionBtn = document.createElement("button");
    actionBtn.type = "button";
    actionBtn.className = "btn btn-ghost btn-sm";
    actionBtn.textContent = "取消";

    actionGroup.appendChild(retryBtn);
    actionGroup.appendChild(actionBtn);

    bottomRow.appendChild(metricsEl);
    bottomRow.appendChild(actionGroup);

    itemEl.appendChild(topRow);
    itemEl.appendChild(trackEl);
    itemEl.appendChild(bottomRow);

    const task = {
      blob,
      uploadName,
      itemEl,
      statusEl,
      fillEl,
      metricsEl,
      retryBtn,
      actionBtn,
      xhr: null,
      state: "queued",
    };

    retryBtn.addEventListener("click", () => {
      retryTransferTask(task);
    });

    actionBtn.addEventListener("click", () => {
      if (task.state === "queued") {
        const idx = pendingQueue.indexOf(task);
        if (idx >= 0) {
          pendingQueue.splice(idx, 1);
        }
        markTaskCanceled(task);
        showToast(`已取消上传 ${task.uploadName}`);
      } else if (task.state === "uploading" && task.xhr) {
        task.state = "canceling";
        actionBtn.disabled = true;
        task.xhr.abort();
      } else if (task.state !== "canceling") {
        transferTasks.delete(task);
        itemEl.remove();
        updateQueueVisibility();
      }
    });

    return task;
  }

  function markTaskCanceled(task) {
    task.state = "canceled";
    task.statusEl.textContent = "已取消";
    task.statusEl.className = "upload-status status-canceled";
    task.fillEl.className = "progress-fill is-canceled";
    task.retryBtn.classList.remove("hidden");
    task.actionBtn.disabled = false;
    task.actionBtn.textContent = "移除";
  }

  function cancelPendingUploadQueue() {
    while (pendingQueue.length > 0) {
      const queuedTask = pendingQueue.shift();
      if (!queuedTask || queuedTask.state !== "queued") {
        continue;
      }
      markTaskCanceled(queuedTask);
    }
  }

  function startTransferTask(task) {
    task.state = "uploading";
    task.statusEl.textContent = "上传中";
    task.statusEl.className = "upload-status status-uploading";
    task.retryBtn.classList.add("hidden");

    const xhr = new XMLHttpRequest();
    task.xhr = xhr;

    const totalSize = task.blob.size;
    const startTime = performance.now();
    let lastSampleTime = startTime;
    let lastSampleBytes = 0;
    let smoothedBps = 0;

    xhr.upload.onprogress = (event) => {
      if (task.state !== "uploading") {
        return;
      }
      const total = event.lengthComputable ? event.total : totalSize;
      const loaded = Math.min(event.loaded, total);
      const percent = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 100;

      const now = performance.now();
      const dt = (now - lastSampleTime) / 1000;
      if (dt >= 0.15) {
        const instantBps = (loaded - lastSampleBytes) / dt;
        smoothedBps = smoothedBps > 0 ? smoothedBps * 0.6 + instantBps * 0.4 : instantBps;
        lastSampleTime = now;
        lastSampleBytes = loaded;
      } else if (smoothedBps === 0 && now > startTime) {
        smoothedBps = loaded / ((now - startTime) / 1000);
      }

      task.fillEl.style.width = `${percent}%`;
      task.metricsEl.textContent =
        `${percent}% · ${formatBytes(loaded)} / ${formatBytes(total)} · ${formatSpeed(smoothedBps)}`;
    };

    const finishTask = (
      nextState,
      statusLabel,
      statusClass,
      fillClass,
      toastMsg,
      isError,
      skipDrain = false
    ) => {
      task.state = nextState;
      task.xhr = null;
      task.statusEl.textContent = statusLabel;
      task.statusEl.className = `upload-status ${statusClass}`;
      task.fillEl.className = `progress-fill ${fillClass}`;
      task.actionBtn.disabled = false;
      task.actionBtn.textContent = "移除";
      const canRetry = nextState === "error" || nextState === "canceled";
      task.retryBtn.classList.toggle("hidden", !canRetry);
      activeUploadCount = Math.max(0, activeUploadCount - 1);
      if (toastMsg) {
        showToast(toastMsg, isError);
      }
      if (!skipDrain) {
        drainUploadQueue();
      }
    };

    xhr.onload = () => {
      if (task.state !== "uploading") {
        return;
      }
      let payload = null;
      try {
        payload = JSON.parse(xhr.responseText);
      } catch (_err) {
        payload = null;
      }

      if (xhr.status === 401) {
        cancelPendingUploadQueue();
        finishTask("error", "未授权", "status-error", "is-error", null, true, true);
        showAuthGate("口令无效或已过期，请重新输入访问口令。");
        return;
      }

      if (xhr.status >= 200 && xhr.status < 300) {
        const elapsedSec = Math.max(0.001, (performance.now() - startTime) / 1000);
        const avgBps = totalSize > 0 ? totalSize / elapsedSec : 0;
        const finalName = (payload && payload.name) || task.uploadName;
        task.fillEl.style.width = "100%";
        task.metricsEl.textContent =
          `100% · ${formatBytes(totalSize)} / ${formatBytes(totalSize)} · ${formatSpeed(avgBps)}`;
        finishTask(
          "done",
          "已完成",
          "status-done",
          "is-done",
          `已上传 ${finalName}`,
          false
        );
        refreshFiles();
        return;
      }

      const errorText =
        xhr.status === 507
          ? "共享目录磁盘剩余空间不足 (507)"
          : (payload && payload.error) || `HTTP ${xhr.status}`;
      finishTask(
        "error",
        `失败 (${xhr.status})`,
        "status-error",
        "is-error",
        `上传失败: ${errorText}`,
        true
      );
    };

    xhr.onerror = () => {
      if (task.state !== "uploading") {
        return;
      }
      finishTask("error", "网络错误", "status-error", "is-error", "上传失败：网络连接异常", true);
    };

    xhr.onabort = () => {
      if (task.state !== "uploading" && task.state !== "canceling") {
        return;
      }
      finishTask(
        "canceled",
        "已取消",
        "status-canceled",
        "is-canceled",
        `已取消上传 ${task.uploadName}`,
        false
      );
    };

    try {
      const { url, headers } = authenticatedRequest("/api/files");
      xhr.open("POST", url, true);
      headers.forEach((value, key) => xhr.setRequestHeader(key, value));
      xhr.setRequestHeader("X-File-Name", encodeURIComponent(task.uploadName));
      xhr.send(task.blob);
    } catch (_err) {
      finishTask("error", "发送失败", "status-error", "is-error", "无法开始上传，请重试", true);
    }
  }

  function drainUploadQueue() {
    while (activeUploadCount < MAX_CONCURRENT_UPLOADS && pendingQueue.length > 0) {
      const nextTask = pendingQueue.shift();
      if (!nextTask || nextTask.state !== "queued") {
        continue;
      }
      activeUploadCount += 1;
      startTransferTask(nextTask);
    }
  }

  function enqueueUploads(entries) {
    if (!entries || entries.length === 0) {
      return;
    }
    if (isReadOnly) {
      showToast("当前处于只读模式，禁止上传文件", true);
      return;
    }
    if (!currentToken) {
      showToast("请先输入访问口令并连接服务端", true);
      return;
    }
    const batchFragment = document.createDocumentFragment();
    for (const entry of entries) {
      const blob = entry.blob || entry;
      const uploadName = entry.name || blob.name || "upload.bin";
      const task = createTransferCard(blob, uploadName);
      transferTasks.add(task);
      batchFragment.appendChild(task.itemEl);
      pendingQueue.push(task);
    }
    uploadQueue.prepend(batchFragment);
    updateQueueVisibility();
    drainUploadQueue();
  }

  function getFileExtension(filename) {
    if (!filename) {
      return "";
    }
    const dotIndex = filename.lastIndexOf(".");
    if (dotIndex < 0 || dotIndex === filename.length - 1) {
      return "";
    }
    return filename.slice(dotIndex).toLowerCase();
  }

  function getPreviewKind(filename) {
    const ext = getFileExtension(filename);
    if (PREVIEW_IMAGE_EXTS.has(ext)) {
      return "image";
    }
    if (PREVIEW_TEXT_EXTS.has(ext)) {
      return "text";
    }
    return null;
  }

  function decodeUtf8Preview(uint8Array, truncated) {
    if (typeof TextDecoder !== "undefined") {
      return new TextDecoder("utf-8").decode(uint8Array, { stream: truncated });
    }
    let result = "";
    const step = 16384;
    for (let i = 0; i < uint8Array.length; i += step) {
      const slice = uint8Array.subarray(i, i + step);
      result += String.fromCharCode.apply(null, slice);
    }
    return result;
  }

  function resetPreviewModalBody() {
    previewNotice.textContent = "";
    previewNotice.classList.add("hidden");
    previewLoading.classList.add("hidden");
    previewError.textContent = "";
    previewError.classList.add("hidden");
    previewImageWrap.classList.add("hidden");
    previewImage.onload = null;
    previewImage.onerror = null;
    previewImage.removeAttribute("src");
    previewImage.alt = "";
    previewText.textContent = "";
    previewText.classList.add("hidden");
    previewCopyBtn.classList.add("hidden");
    previewCopyBtn.disabled = false;
    previewCopyBtn.textContent = "一键复制全文";
    previewCurrentText = "";
  }

  function syncBodyModalState() {
    const anyOpen =
      !previewModal.classList.contains("hidden") ||
      !renameModal.classList.contains("hidden");
    document.body.classList.toggle("modal-open", anyOpen);
  }

  function closePreviewModal() {
    if (previewAbortController) {
      previewAbortController.abort();
      previewAbortController = null;
    }
    resetPreviewModalBody();
    previewModal.classList.add("hidden");
    syncBodyModalState();
    if (previewReturnFocusEl && typeof previewReturnFocusEl.focus === "function") {
      previewReturnFocusEl.focus({ preventScroll: true });
    }
    previewReturnFocusEl = null;
  }

  function closeRenameModal() {
    renameModal.classList.add("hidden");
    renameSourceName = "";
    renameInput.value = "";
    renameError.textContent = "";
    renameError.classList.add("hidden");
    renameSubmitBtn.disabled = false;
    renameCancelBtn.disabled = false;
    renamingFile = false;
    syncBodyModalState();
    if (renameReturnFocusEl && typeof renameReturnFocusEl.focus === "function") {
      renameReturnFocusEl.focus({ preventScroll: true });
    }
    renameReturnFocusEl = null;
  }

  function openRenameModal(fileMeta, triggerEl) {
    if (!currentToken || !fileMeta || !fileMeta.name) {
      return;
    }
    renameReturnFocusEl = triggerEl || document.activeElement;
    renameSourceName = fileMeta.name;
    renameModalMeta.textContent = `原文件名：${fileMeta.name}`;
    renameInput.value = fileMeta.name;
    renameError.textContent = "";
    renameError.classList.add("hidden");
    renameSubmitBtn.disabled = false;
    renameCancelBtn.disabled = false;
    renamingFile = false;
    renameModal.classList.remove("hidden");
    syncBodyModalState();
    renameInput.focus({ preventScroll: true });
    const dotIndex = fileMeta.name.lastIndexOf(".");
    if (dotIndex > 0) {
      renameInput.setSelectionRange(0, dotIndex);
    } else {
      renameInput.select();
    }
  }

  async function openPreviewModal(fileMeta, kind, triggerEl) {
    if (!currentToken) {
      return;
    }
    if (previewAbortController) {
      previewAbortController.abort();
      previewAbortController = null;
    }
    resetPreviewModalBody();
    previewReturnFocusEl = triggerEl || document.activeElement;

    const filename = fileMeta.name || "";
    const encodedName = encodeURIComponent(filename);
    const encodedToken = encodeURIComponent(currentToken);

    previewModalTitle.textContent = filename;
    previewModalMeta.textContent =
      `${formatBytes(fileMeta.size)} · ${formatTimestamp(fileMeta.modified_at)}`;
    previewDownloadLink.href = `/api/files/${encodedName}?token=${encodedToken}`;
    previewDownloadLink.download = filename;

    previewModal.classList.remove("hidden");
    document.body.classList.add("modal-open");
    previewCloseBtn.focus({ preventScroll: true });

    if (kind === "image") {
      previewLoading.textContent = "正在加载原图…";
      previewLoading.classList.remove("hidden");
      previewImage.alt = filename;
      previewImage.onload = () => {
        previewLoading.classList.add("hidden");
        previewImageWrap.classList.remove("hidden");
      };
      previewImage.onerror = () => {
        previewLoading.classList.add("hidden");
        previewError.textContent = "图片加载失败，请尝试刷新或直接下载。";
        previewError.classList.remove("hidden");
      };
      previewImage.src = `/api/files/${encodedName}?inline=1&token=${encodedToken}`;
      return;
    }

    const controller = new AbortController();
    previewAbortController = controller;
    previewLoading.textContent = "正在加载文本预览…";
    previewLoading.classList.remove("hidden");

    try {
      const { url, headers } = authenticatedRequest(`/api/files/${encodedName}?inline=1`, {
        Range: `bytes=0-${TEXT_PREVIEW_MAX_BYTES - 1}`,
      });
      const response = await window.fetch(url, {
        method: "GET",
        headers,
        cache: "no-store",
        signal: controller.signal,
      });
      if (previewAbortController !== controller) {
        return;
      }
      if (response.status === 401) {
        closePreviewModal();
        showAuthGate("口令无效或已过期，请重新输入访问口令。");
        return;
      }
      const emptyFile = response.status === 416 && response.headers.get("Content-Range") === "bytes */0";
      if (!response.ok && !emptyFile) {
        let errMsg = `预览加载失败 (${response.status})`;
        try {
          const errData = await response.json();
          if (errData && errData.error) {
            errMsg = errData.error;
          }
        } catch (_err) {
          // Ignore non-JSON error payload.
        }
        previewLoading.classList.add("hidden");
        previewError.textContent = errMsg;
        previewError.classList.remove("hidden");
        return;
      }

      const buffer = emptyFile ? new ArrayBuffer(0) : await response.arrayBuffer();
      if (previewAbortController !== controller) {
        return;
      }

      let totalBytes = buffer.byteLength;
      let isTruncated = false;
      if (response.status === 206) {
        const contentRange = response.headers.get("Content-Range") || "";
        const slashIdx = contentRange.lastIndexOf("/");
        if (slashIdx >= 0) {
          const parsedTotal = Number(contentRange.slice(slashIdx + 1));
          if (Number.isFinite(parsedTotal) && parsedTotal > buffer.byteLength) {
            totalBytes = parsedTotal;
            isTruncated = true;
          }
        }
      } else if (buffer.byteLength > TEXT_PREVIEW_MAX_BYTES) {
        isTruncated = true;
      }

      const viewBytes =
        buffer.byteLength > TEXT_PREVIEW_MAX_BYTES
          ? new Uint8Array(buffer, 0, TEXT_PREVIEW_MAX_BYTES)
          : new Uint8Array(buffer);
      const decodedText = decodeUtf8Preview(viewBytes, isTruncated);

      previewLoading.classList.add("hidden");
      if (isTruncated) {
        previewCopyBtn.textContent = "复制预览内容";
        previewNotice.textContent =
          `文件较大，当前仅安全预览前 512 KiB（总大小 ${formatBytes(totalBytes)}），完整内容请点击右上角「下载」。`;
        previewNotice.classList.remove("hidden");
      }

      previewCurrentText = decodedText;
      previewText.textContent = decodedText;
      previewText.classList.remove("hidden");
      previewCopyBtn.classList.remove("hidden");
      previewCopyBtn.disabled = false;
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      previewLoading.classList.add("hidden");
      previewError.textContent = "预览加载失败：网络连接异常";
      previewError.classList.remove("hidden");
    } finally {
      if (previewAbortController === controller) {
        previewAbortController = null;
      }
    }
  }

  function getFilteredFiles() {
    const query = fileSearchQuery.trim().toLowerCase();
    const filtered = query
      ? allFiles.filter((fileMeta) => (fileMeta.name || "").toLowerCase().includes(query))
      : allFiles.slice();

    if (fileSortMode === "name") {
      filtered.sort((a, b) =>
        (a.name || "").localeCompare(b.name || "", undefined, {
          numeric: true,
          sensitivity: "base",
        })
      );
    } else if (fileSortMode === "size") {
      filtered.sort((a, b) => {
        const sizeDiff = (Number(b.size) || 0) - (Number(a.size) || 0);
        if (sizeDiff !== 0) {
          return sizeDiff;
        }
        return (a.name || "").localeCompare(b.name || "", undefined, {
          numeric: true,
          sensitivity: "base",
        });
      });
    }
    return filtered;
  }

  function syncSelectionControls() {
    const visibleFiles = getFilteredFiles();
    const totalSelected = selectedFileNames.size;
    let visibleSelected = 0;
    for (const fileMeta of visibleFiles) {
      if (selectedFileNames.has(fileMeta.name)) {
        visibleSelected += 1;
      }
    }

    selectAllFilesCheckbox.disabled = visibleFiles.length === 0 || batchDeleting;
    invertSelectionBtn.disabled = visibleFiles.length === 0 || batchDeleting;
    if (visibleFiles.length === 0 || visibleSelected === 0) {
      selectAllFilesCheckbox.checked = false;
      selectAllFilesCheckbox.indeterminate = false;
    } else if (visibleSelected === visibleFiles.length) {
      selectAllFilesCheckbox.checked = true;
      selectAllFilesCheckbox.indeterminate = false;
    } else {
      selectAllFilesCheckbox.checked = false;
      selectAllFilesCheckbox.indeterminate = true;
    }

    selectedCountLabel.textContent = `已选 ${totalSelected} 项`;
    if (batchDeleting) {
      batchDeleteBtn.disabled = true;
      batchDeleteBtn.textContent = "正在删除…";
    } else {
      batchDeleteBtn.disabled = isReadOnly || totalSelected === 0 || zipDownloading;
      batchDeleteBtn.textContent =
        totalSelected > 0 ? `批量删除 (${totalSelected})` : "批量删除";
    }

    if (zipDownloading) {
      downloadZipBtn.disabled = true;
      downloadZipBtn.textContent = "正在打包…";
    } else {
      downloadZipBtn.disabled = totalSelected === 0 || batchDeleting;
      downloadZipBtn.textContent =
        totalSelected > 0 ? `打包下载 (ZIP · ${totalSelected})` : "打包下载 (ZIP)";
    }
  }

  function getFileCacheKey(fileMeta) {
    return `${fileMeta.name || ""}\0${fileMeta.size ?? ""}\0${fileMeta.modified_at || ""}`;
  }

  function createFileHashBox(sha256Hex) {
    const hashBox = document.createElement("div");
    hashBox.className = "file-hash-box";

    const hashMain = document.createElement("div");
    hashMain.className = "file-hash-main";

    const hashLabel = document.createElement("span");
    hashLabel.className = "file-hash-label";
    hashLabel.textContent = "SHA-256:";

    const hashValue = document.createElement("code");
    hashValue.className = "file-hash-value";
    hashValue.textContent = sha256Hex;

    hashMain.appendChild(hashLabel);
    hashMain.appendChild(hashValue);

    const copyHashBtn = document.createElement("button");
    copyHashBtn.type = "button";
    copyHashBtn.className = "btn btn-ghost btn-sm";
    copyHashBtn.textContent = "复制哈希";
    copyHashBtn.addEventListener("click", () => {
      copyText(sha256Hex, copyHashBtn);
    });

    hashBox.appendChild(hashMain);
    hashBox.appendChild(copyHashBtn);
    return hashBox;
  }

  function isPreviewableImageFile(filename) {
    return PREVIEW_IMAGE_EXTS.has(getFileExtension(filename));
  }

  function getFileExtensionLabel(filename) {
    const ext = getFileExtension(filename);
    if (!ext) {
      return "FILE";
    }
    return ext.slice(1).slice(0, 6).toUpperCase();
  }

  function createFileIconPlaceholder(filename) {
    const placeholder = document.createElement("div");
    placeholder.className = "file-type-placeholder";

    const docGlyph = document.createElement("div");
    docGlyph.className = "file-type-doc";
    docGlyph.setAttribute("aria-hidden", "true");

    const extTag = document.createElement("span");
    extTag.className = "file-type-ext";
    extTag.textContent = getFileExtensionLabel(filename);

    placeholder.appendChild(docGlyph);
    placeholder.appendChild(extTag);
    return placeholder;
  }

  function createFileThumbnailFrame(fileMeta, previewKind) {
    const thumbFrame = document.createElement("div");
    thumbFrame.className = "file-thumb-frame";
    const filename = fileMeta.name || "";

    let visualNode;
    if (isPreviewableImageFile(filename) && currentToken) {
      const img = document.createElement("img");
      img.className = "file-thumb-img";
      img.loading = "lazy";
      img.setAttribute("loading", "lazy");
      img.decoding = "async";
      img.alt = filename;
      img.src =
        `/api/files/${encodeURIComponent(filename)}?inline=1` +
        `&token=${encodeURIComponent(currentToken)}`;
      img.addEventListener("error", () => {
        const parent = img.parentElement;
        if (parent) {
          parent.replaceChildren(createFileIconPlaceholder(filename));
        }
      });
      visualNode = img;
    } else {
      visualNode = createFileIconPlaceholder(filename);
    }

    if (previewKind) {
      const triggerBtn = document.createElement("button");
      triggerBtn.type = "button";
      triggerBtn.className = "file-thumb-trigger";
      triggerBtn.setAttribute("aria-label", `预览 ${filename}`);
      triggerBtn.appendChild(visualNode);
      triggerBtn.addEventListener("click", () => {
        openPreviewModal(fileMeta, previewKind, triggerBtn);
      });
      thumbFrame.appendChild(triggerBtn);
    } else {
      thumbFrame.appendChild(visualNode);
    }
    return thumbFrame;
  }

  function createFileItemNode(fileMeta) {
    const isGrid = fileViewMode === "grid";
    const row = document.createElement("article");
    row.className = isGrid ? "file-item is-grid-card" : "file-item";
    const fileKey = getFileCacheKey(fileMeta);

    const selectWrap = document.createElement("label");
    selectWrap.className = "file-select";

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "checkbox-input file-checkbox";
    checkbox.checked = selectedFileNames.has(fileMeta.name);
    checkbox.setAttribute("aria-label", `选择 ${fileMeta.name || "文件"}`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        selectedFileNames.add(fileMeta.name);
      } else {
        selectedFileNames.delete(fileMeta.name);
      }
      row.classList.toggle("is-selected", checkbox.checked);
      syncSelectionControls();
    });
    row.classList.toggle("is-selected", checkbox.checked);
    selectWrap.appendChild(checkbox);

    const info = document.createElement("div");
    info.className = "file-info";

    const nameEl = document.createElement("div");
    nameEl.className = "file-name";
    nameEl.textContent = fileMeta.name || "";

    const metaEl = document.createElement("div");
    metaEl.className = "file-meta";
    metaEl.textContent = `${formatBytes(fileMeta.size)} · ${formatTimestamp(fileMeta.modified_at)}`;

    info.appendChild(nameEl);
    info.appendChild(metaEl);

    const previewKind = getPreviewKind(fileMeta.name);
    if (isGrid) {
      const gridHeader = document.createElement("div");
      gridHeader.className = "file-grid-header";
      gridHeader.appendChild(selectWrap);

      const gridExt = document.createElement("span");
      gridExt.className = "file-grid-ext";
      gridExt.textContent = getFileExtensionLabel(fileMeta.name);
      gridHeader.appendChild(gridExt);

      row.appendChild(gridHeader);
      row.appendChild(createFileThumbnailFrame(fileMeta, previewKind));
      row.appendChild(info);
    } else {
      const mainGroup = document.createElement("div");
      mainGroup.className = "file-item-main";
      mainGroup.appendChild(selectWrap);
      mainGroup.appendChild(info);
      row.appendChild(mainGroup);
    }

    const actions = document.createElement("div");
    actions.className = "file-actions";

    if (previewKind) {
      const previewBtn = document.createElement("button");
      previewBtn.type = "button";
      previewBtn.className = "btn btn-ghost btn-sm";
      previewBtn.textContent = "预览";
      previewBtn.addEventListener("click", () => {
        openPreviewModal(fileMeta, previewKind, previewBtn);
      });
      actions.appendChild(previewBtn);
    }

    const sha256Btn = document.createElement("button");
    sha256Btn.type = "button";
    sha256Btn.className = "btn btn-ghost btn-sm";
    sha256Btn.textContent = "SHA-256";
    sha256Btn.addEventListener("click", async () => {
      sha256Btn.disabled = true;
      sha256Btn.textContent = "计算中…";
      try {
        const result = await apiRequest(
          `/api/files/${encodeURIComponent(fileMeta.name)}/sha256`,
          { method: "GET" }
        );
        const digestHex = (result && typeof result.sha256 === "string") ? result.sha256 : "";
        if (!digestHex) {
          throw new Error("未获取到有效的 SHA-256 校验和");
        }
        fileSha256Cache.set(fileKey, digestHex);
        const existingBox = row.querySelector(".file-hash-box");
        const nextBox = createFileHashBox(digestHex);
        if (existingBox) {
          existingBox.replaceWith(nextBox);
        } else {
          row.appendChild(nextBox);
        }
        showToast(`已计算 ${fileMeta.name} 的 SHA-256`);
      } catch (err) {
        if (err.status !== 401) {
          showToast((err && err.message) || "计算 SHA-256 失败", true);
        }
      } finally {
        sha256Btn.disabled = false;
        sha256Btn.textContent = "SHA-256";
      }
    });
    actions.appendChild(sha256Btn);

    if (!isReadOnly) {
      const renameBtn = document.createElement("button");
      renameBtn.type = "button";
      renameBtn.className = "btn btn-ghost btn-sm";
      renameBtn.textContent = "重命名";
      renameBtn.addEventListener("click", () => {
        openRenameModal(fileMeta, renameBtn);
      });
      actions.appendChild(renameBtn);
    }

    const downloadLink = document.createElement("a");
    downloadLink.className = "btn btn-primary btn-sm";
    downloadLink.textContent = "下载";
    downloadLink.href =
      `/api/files/${encodeURIComponent(fileMeta.name)}?token=${encodeURIComponent(currentToken)}`;
    downloadLink.download = fileMeta.name || "";
    downloadLink.rel = "noopener";
    actions.appendChild(downloadLink);

    if (!isReadOnly) {
      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "btn btn-danger btn-sm";
      deleteBtn.textContent = "删除";
      deleteBtn.addEventListener("click", async () => {
        deleteBtn.disabled = true;
        try {
          await apiRequest(`/api/files/${encodeURIComponent(fileMeta.name)}`, {
            method: "DELETE",
          });
          selectedFileNames.delete(fileMeta.name);
          showToast(`已删除 ${fileMeta.name}`);
          await refreshFiles();
        } catch (err) {
          if (err.status !== 401) {
            showToast(err.message || "删除文件失败", true);
          }
        } finally {
          deleteBtn.disabled = false;
        }
      });
      actions.appendChild(deleteBtn);
    }

    row.appendChild(actions);
    const cachedDigest = fileSha256Cache.get(fileKey);
    if (cachedDigest) {
      row.appendChild(createFileHashBox(cachedDigest));
    }
    return row;
  }

  function renderFilteredFiles() {
    const visibleFiles = getFilteredFiles();
    const hasQuery = fileSearchQuery.trim().length > 0;
    fileCount.textContent = hasQuery
      ? `${visibleFiles.length}/${allFiles.length}`
      : String(allFiles.length);

    if (allFiles.length === 0) {
      filesEmptyState.textContent = isReadOnly
        ? "当前为只读模式，暂无共享文件。"
        : "暂无共享文件，选择、拖拽文件或 Ctrl+V 粘贴截图即可上传。";
      filesEmptyState.classList.remove("hidden");
    } else if (visibleFiles.length === 0) {
      filesEmptyState.textContent = "未找到匹配当前搜索关键词的文件。";
      filesEmptyState.classList.remove("hidden");
    } else {
      filesEmptyState.classList.add("hidden");
    }

    const fragment = document.createDocumentFragment();
    for (const fileMeta of visibleFiles) {
      fragment.appendChild(createFileItemNode(fileMeta));
    }
    fileList.replaceChildren(fragment);
    syncSelectionControls();
  }

  function renderFileItems(files) {
    allFiles = Array.isArray(files) ? files : [];
    const validNames = new Set(allFiles.map((fileMeta) => fileMeta.name));
    const validCacheKeys = new Set(allFiles.map((fileMeta) => getFileCacheKey(fileMeta)));
    for (const key of Array.from(fileSha256Cache.keys())) {
      if (!validCacheKeys.has(key)) {
        fileSha256Cache.delete(key);
      }
    }
    for (const name of Array.from(selectedFileNames)) {
      if (!validNames.has(name)) {
        selectedFileNames.delete(name);
      }
    }
    renderFilteredFiles();
    updateStorageStatsDisplay();
  }

  async function handleBatchDelete() {
    if (batchDeleting || zipDownloading || selectedFileNames.size === 0 || !currentToken) {
      return;
    }
    const filesToDelete = allFiles
      .map((fileMeta) => fileMeta.name)
      .filter((name) => selectedFileNames.has(name));
    if (filesToDelete.length === 0) {
      return;
    }
    if (
      !window.confirm(
        `确定要永久删除选中的 ${filesToDelete.length} 个文件吗？此操作不可撤销。`
      )
    ) {
      return;
    }

    batchDeleting = true;
    syncSelectionControls();
    try {
      const result = await apiRequest("/api/files/batch-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ files: filesToDelete }),
      });
      const deleted = Array.isArray(result.deleted) ? result.deleted : [];
      const notFound = Array.isArray(result.not_found) ? result.not_found : [];
      for (const name of filesToDelete) {
        selectedFileNames.delete(name);
      }
      if (notFound.length > 0) {
        showToast(`已删除 ${deleted.length} 个文件（${notFound.length} 个已不存在）`);
      } else {
        showToast(`已删除 ${deleted.length} 个文件`);
      }
      await refreshFiles({ silent: true });
    } catch (err) {
      if (err.status !== 401) {
        showToast((err && err.message) || "批量删除失败", true);
      }
    } finally {
      batchDeleting = false;
      syncSelectionControls();
    }
  }

  async function handleDownloadZip() {
    if (zipDownloading || batchDeleting || selectedFileNames.size === 0 || !currentToken) {
      return;
    }
    const filesToZip = allFiles
      .map((fileMeta) => fileMeta.name)
      .filter((name) => selectedFileNames.has(name));
    if (filesToZip.length === 0) {
      return;
    }

    zipDownloading = true;
    syncSelectionControls();
    try {
      const { url, headers } = authenticatedRequest("/api/files/zip", {
        "Content-Type": "application/json",
      });
      const response = await window.fetch(url, {
        method: "POST",
        headers,
        body: JSON.stringify({ files: filesToZip }),
        cache: "no-store",
      });

      if (response.status === 401) {
        showAuthGate("口令无效或已过期，请重新输入访问口令。");
        return;
      }

      if (!response.ok) {
        let errMsg = `打包下载失败 (${response.status})`;
        try {
          const errData = await response.json();
          if (errData && errData.error) {
            errMsg = errData.error;
          }
        } catch (_err) {
          // Ignore non-JSON error payload.
        }
        showToast(errMsg, true);
        if (response.status === 404) {
          await refreshFiles({ silent: true });
        }
        return;
      }

      const blob = await response.blob();
      const blobUrl = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = blobUrl;
      link.download = "landrop-bundle.zip";
      link.rel = "noopener";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      window.setTimeout(() => {
        window.URL.revokeObjectURL(blobUrl);
      }, 10000);
      showToast(`已打包 ${filesToZip.length} 个文件为 ZIP`);
    } catch (_err) {
      showToast("打包下载失败：网络连接异常", true);
    } finally {
      zipDownloading = false;
      syncSelectionControls();
    }
  }

  function createSerializedRefresher(buttonEl, taskFn, errorMessage) {
    let active = false;
    let queued = false;
    let queuedSilent = true;

    async function run(options = {}) {
      const silent = Boolean(options && options.silent);
      if (active) {
        queued = true;
        queuedSilent = queuedSilent && silent;
        return;
      }
      active = true;
      if (!silent && buttonEl) {
        buttonEl.disabled = true;
      }
      try {
        await taskFn();
      } catch (err) {
        if (!silent && err && err.status !== 401) {
          showToast((err && err.message) || errorMessage, true);
        }
      } finally {
        if (!silent && buttonEl) {
          buttonEl.disabled = false;
        }
        active = false;
        if (queued) {
          const nextSilent = queuedSilent;
          queued = false;
          queuedSilent = true;
          run({ silent: nextSilent });
        }
      }
    }

    return run;
  }

  const refreshFiles = createSerializedRefresher(
    refreshFilesBtn,
    async () => {
      const [filesData, infoData] = await Promise.all([
        apiRequest("/api/files", { method: "GET" }),
        apiRequest("/api/info", { method: "GET" }),
      ]);
      if (infoData && typeof infoData.read_only === "boolean" && infoData.read_only !== isReadOnly) {
        applyReadOnlyMode(infoData.read_only);
        renderClipboardItems(currentClipboardItems);
      }
      if (infoData && infoData.storage) {
        updateStorageStatsDisplay(infoData.storage);
      }
      renderFileItems(filesData.files);
    },
    "刷新文件列表失败"
  );

  function splitTrailingUrlPunctuation(rawUrl) {
    let url = rawUrl;
    let trailing = "";
    while (url.length > 0) {
      const last = url[url.length - 1];
      if (".,;:!?\"'<>]}>，。；：！？、》」】）".includes(last)) {
        trailing = last + trailing;
        url = url.slice(0, -1);
      } else if (last === ")") {
        const openCount = (url.match(/\(/g) || []).length;
        const closeCount = (url.match(/\)/g) || []).length;
        if (closeCount > openCount) {
          trailing = last + trailing;
          url = url.slice(0, -1);
        } else {
          break;
        }
      } else {
        break;
      }
    }
    return { url, trailing };
  }

  function isSafeHttpUrl(candidate) {
    try {
      const parsed = new URL(candidate);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (_err) {
      return false;
    }
  }

  function appendLinkifiedText(container, text) {
    const value = typeof text === "string" ? text : "";
    if (!value) {
      return;
    }
    URL_PATTERN.lastIndex = 0;
    let lastIndex = 0;
    let match = URL_PATTERN.exec(value);
    while (match !== null) {
      if (match.index > lastIndex) {
        container.appendChild(
          document.createTextNode(value.slice(lastIndex, match.index))
        );
      }
      const rawMatch = match[0];
      const { url, trailing } = splitTrailingUrlPunctuation(rawMatch);
      if (url && isSafeHttpUrl(url)) {
        const link = document.createElement("a");
        link.className = "clip-link";
        link.href = url;
        link.textContent = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        container.appendChild(link);
        if (trailing) {
          container.appendChild(document.createTextNode(trailing));
        }
      } else {
        container.appendChild(document.createTextNode(rawMatch));
      }
      lastIndex = match.index + rawMatch.length;
      match = URL_PATTERN.exec(value);
    }
    if (lastIndex < value.length) {
      container.appendChild(document.createTextNode(value.slice(lastIndex)));
    }
  }

  function createClipboardItemNode(item) {
    const isPinned = Boolean(item.pinned);
    const card = document.createElement("article");
    card.className = isPinned ? "clip-item is-pinned" : "clip-item";

    const meta = document.createElement("div");
    meta.className = "clip-meta";

    const leftMetaEl = document.createElement("div");
    leftMetaEl.className = "clip-meta-left";
    if (isPinned) {
      const pinBadge = document.createElement("span");
      pinBadge.className = "clip-pin-badge";
      pinBadge.textContent = "已置顶";
      leftMetaEl.appendChild(pinBadge);
    }

    const senderEl = document.createElement("span");
    senderEl.textContent = `来源: ${item.sender || "未知"}`;
    leftMetaEl.appendChild(senderEl);

    const rightMetaEl = document.createElement("span");
    const sizeLabel = formatBytes(utf8ByteLength(item.text || ""));
    rightMetaEl.textContent = `${formatTimestamp(item.created_at)} · ${sizeLabel}`;

    meta.appendChild(leftMetaEl);
    meta.appendChild(rightMetaEl);

    const textEl = document.createElement("pre");
    textEl.className = "clip-text";
    appendLinkifiedText(textEl, item.text || "");

    const actions = document.createElement("div");
    actions.className = "clip-actions";

    if (!isReadOnly) {
      const pinBtn = document.createElement("button");
      pinBtn.type = "button";
      pinBtn.className = isPinned ? "btn btn-ghost btn-sm is-pinned-btn" : "btn btn-ghost btn-sm";
      pinBtn.textContent = isPinned ? "取消置顶" : "置顶";
      pinBtn.setAttribute("aria-pressed", isPinned ? "true" : "false");
      pinBtn.addEventListener("click", async () => {
        pinBtn.disabled = true;
        try {
          const updated = await apiRequest(
            `/api/clipboard/${encodeURIComponent(item.id)}/pin`,
            { method: "POST" }
          );
          const nowPinned = Boolean(updated && updated.pinned);
          showToast(nowPinned ? "已置顶该条剪贴板" : "已取消置顶");
          await refreshClipboard({ silent: true });
        } catch (err) {
          if (err.status !== 401) {
            showToast((err && err.message) || "切换置顶状态失败", true);
          }
        } finally {
          pinBtn.disabled = false;
        }
      });
      actions.appendChild(pinBtn);

      const saveMdBtn = document.createElement("button");
      saveMdBtn.type = "button";
      saveMdBtn.className = "btn btn-ghost btn-sm";
      saveMdBtn.textContent = "存为 .md";
      saveMdBtn.addEventListener("click", async () => {
        saveMdBtn.disabled = true;
        try {
          const savedMeta = await apiRequest(
            `/api/clipboard/${encodeURIComponent(item.id)}/save`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({}),
            }
          );
          const savedName = (savedMeta && savedMeta.name) || "Markdown 文件";
          showToast(`已保存为 ${savedName}`);
          await refreshFiles({ silent: true });
        } catch (err) {
          if (err.status !== 401) {
            showToast((err && err.message) || "存为 .md 失败", true);
          }
        } finally {
          saveMdBtn.disabled = false;
        }
      });
      actions.appendChild(saveMdBtn);
    }

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-ghost btn-sm";
    copyBtn.textContent = "复制";
    copyBtn.addEventListener("click", () => {
      copyText(item.text || "", copyBtn);
    });
    actions.appendChild(copyBtn);

    if (!isReadOnly) {
      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "btn btn-danger btn-sm";
      deleteBtn.textContent = "删除";
      deleteBtn.addEventListener("click", async () => {
        deleteBtn.disabled = true;
        try {
          await apiRequest(`/api/clipboard/${encodeURIComponent(item.id)}`, {
            method: "DELETE",
          });
          showToast("已删除该条记录");
          await refreshClipboard();
        } catch (err) {
          if (err.status !== 401) {
            showToast(err.message || "删除失败", true);
          }
        } finally {
          deleteBtn.disabled = false;
        }
      });
      actions.appendChild(deleteBtn);
    }

    card.appendChild(meta);
    card.appendChild(textEl);
    card.appendChild(actions);
    return card;
  }

  function renderClipboardItems(items) {
    const safeItems = Array.isArray(items) ? items : [];
    currentClipboardItems = safeItems;
    historyCount.textContent = String(safeItems.length);
    emptyState.textContent = isReadOnly
      ? "当前为只读模式，暂无剪贴板记录。"
      : "暂无记录，在上方输入内容并点击发送即可同步到局域网设备。";
    emptyState.classList.toggle("hidden", safeItems.length > 0);
    clearClipboardBtn.disabled = isReadOnly || safeItems.length === 0 || clearingClipboard;
    const fragment = document.createDocumentFragment();
    for (const item of safeItems) {
      fragment.appendChild(createClipboardItemNode(item));
    }
    clipboardList.replaceChildren(fragment);
  }

  async function handleClearClipboard() {
    if (clearingClipboard || !currentToken || clipboardList.children.length === 0) {
      return;
    }
    if (!window.confirm("确定要清空全部剪贴板历史记录吗？")) {
      return;
    }
    clearingClipboard = true;
    clearClipboardBtn.disabled = true;
    try {
      const result = await apiRequest("/api/clipboard", { method: "DELETE" });
      const cleared = typeof result.cleared === "number" ? result.cleared : 0;
      showToast(cleared > 0 ? `已清空 ${cleared} 条剪贴板记录` : "剪贴板已是空的");
      await refreshClipboard({ silent: true });
    } catch (err) {
      if (err.status !== 401) {
        showToast((err && err.message) || "清空剪贴板失败", true);
      }
    } finally {
      clearingClipboard = false;
      clearClipboardBtn.disabled = clipboardList.children.length === 0;
    }
  }

  const refreshClipboard = createSerializedRefresher(
    refreshBtn,
    async () => {
      const data = await apiRequest("/api/clipboard", { method: "GET" });
      renderClipboardItems(data.items);
    },
    "刷新剪贴板失败"
  );

  async function refreshAll(options = {}) {
    await Promise.all([refreshFiles(options), refreshClipboard(options)]);
  }

  async function pollSyncTick() {
    if (!currentToken || workspaceSection.classList.contains("hidden") || pollTickInFlight) {
      return;
    }
    pollTickInFlight = true;
    const token = currentToken;
    try {
      const info = await apiRequest("/api/info", { method: "GET" });
      if (currentToken !== token || workspaceSection.classList.contains("hidden")) {
        return;
      }
      const restarted = serverInstance !== info.instance_id;
      if (restarted) {
        fileSha256Cache.clear();
        selectedFileNames.clear();
        closePreviewModal();
        closeRenameModal();
        showWorkspace(info, false);
      } else if (typeof info.read_only === "boolean" && info.read_only !== isReadOnly) {
        applyReadOnlyMode(info.read_only);
        renderFilteredFiles();
        renderClipboardItems(currentClipboardItems);
      }
      if (
        typeof info.sync_version === "number" &&
        (restarted || needsResync || info.sync_version !== lastKnownSyncVersion)
      ) {
        needsResync = false;
        lastKnownSyncVersion = info.sync_version;
        await refreshAll({ silent: true });
      }
    } catch (_err) {
      // 401 is handled inside apiRequest; transient errors stay quiet in polling mode.
    } finally {
      pollTickInFlight = false;
    }
  }

  function startPollingMode() {
    if (!currentToken || workspaceSection.classList.contains("hidden")) {
      return;
    }
    setSyncStatus("polling");
    pollSyncTick();
    if (pollTimer === null) {
      pollTimer = window.setInterval(pollSyncTick, POLL_INTERVAL_MS);
    }
    if (typeof window.EventSource === "function" && sseRetryTimer === null) {
      sseRetryTimer = window.setTimeout(() => {
        sseRetryTimer = null;
        if (currentToken && !workspaceSection.classList.contains("hidden")) {
          openEventSource();
        }
      }, SSE_RECOVERY_RETRY_MS);
    }
  }

  function openEventSource() {
    if (!currentToken || typeof window.EventSource !== "function") {
      startPollingMode();
      return;
    }

    closeEventSource();
    clearSseRetryTimer();
    const es = new window.EventSource(
      `/api/events?token=${encodeURIComponent(currentToken)}`
    );
    eventSource = es;

    es.onopen = () => {
      if (eventSource !== es) {
        return;
      }
      sseErrorCount = 0;
      stopPolling();
      clearSseRetryTimer();
      setSyncStatus("live");
    };

    es.addEventListener("connected", (event) => {
      if (eventSource !== es) {
        return;
      }
      sseErrorCount = 0;
      stopPolling();
      clearSseRetryTimer();
      setSyncStatus("live");
      if (needsResync) {
        pollSyncTick();
        return;
      }
      try {
        const payload = JSON.parse(event.data || "{}");
        if (
          typeof payload.version === "number" &&
          payload.version !== lastKnownSyncVersion
        ) {
          lastKnownSyncVersion = payload.version;
          refreshAll({ silent: true });
        }
      } catch (_err) {
        // Ignore malformed handshake payload.
      }
    });

    es.addEventListener("update", (event) => {
      if (eventSource !== es) {
        return;
      }
      sseErrorCount = 0;
      setSyncStatus("live");
      try {
        const payload = JSON.parse(event.data || "{}");
        if (typeof payload.version === "number") {
          if (payload.version <= lastKnownSyncVersion) {
            return;
          }
          lastKnownSyncVersion = payload.version;
        }
        if (payload.kind === "clipboard") {
          refreshClipboard({ silent: true });
        } else if (payload.kind === "files") {
          refreshFiles({ silent: true });
        } else {
          refreshAll({ silent: true });
        }
      } catch (_err) {
        refreshAll({ silent: true });
      }
    });

    es.onerror = () => {
      if (eventSource !== es) {
        return;
      }
      sseErrorCount += 1;
      needsResync = true;
      if (es.readyState !== window.EventSource.CLOSED && sseErrorCount < SSE_FALLBACK_ERRORS) {
        setSyncStatus("reconnecting");
        return;
      }
      closeEventSource();
      startPollingMode();
    };
  }

  function startRealtimeSync(initialVersion) {
    stopRealtimeSync();
    lastKnownSyncVersion = typeof initialVersion === "number" ? initialVersion : 0;
    if (typeof window.EventSource !== "function") {
      startPollingMode();
      return;
    }
    setSyncStatus("reconnecting");
    openEventSource();
  }

  async function connectAndLoad() {
    if (!currentToken) {
      showAuthGate("请输入服务端终端显示的访问口令以连接 LanDrop。");
      return;
    }
    try {
      const info = await apiRequest("/api/info", { method: "GET" });
      showWorkspace(info);
      await refreshAll();
    } catch (err) {
      if (err.status !== 401) {
        showAuthGate(`无法连接服务端：${err.message}`);
      }
    }
  }

  async function handleSend() {
    if (sendBtn.disabled) {
      return;
    }
    if (isReadOnly) {
      showToast("当前处于只读模式，禁止发送剪贴板内容", true);
      return;
    }
    const text = clipboardInput.value;
    if (!text.trim()) {
      showToast("请输入非空文本内容", true);
      clipboardInput.focus();
      return;
    }
    if (utf8ByteLength(text) > MAX_CLIPBOARD_BYTES) {
      showToast("文本 UTF-8 长度超过 1 MiB 上限", true);
      return;
    }

    sendBtn.disabled = true;
    try {
      await apiRequest("/api/clipboard", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (clipboardInput.value === text) {
        clipboardInput.value = "";
        updateByteCounter();
      }
      showToast("已发送到局域网剪贴板");
      await refreshClipboard();
    } catch (err) {
      if (err.status !== 401) {
        showToast(err.message || "发送失败", true);
      }
    } finally {
      sendBtn.disabled = false;
    }
  }

  function extractClipboardFiles(clipboardData) {
    const collected = [];
    if (clipboardData.items && clipboardData.items.length > 0) {
      for (const item of clipboardData.items) {
        if (item.kind === "file") {
          const file = item.getAsFile();
          if (file) {
            collected.push(file);
          }
        }
      }
    } else if (clipboardData.files && clipboardData.files.length > 0) {
      for (const file of clipboardData.files) {
        collected.push(file);
      }
    }

    return collected.map((file, idx) => ({
      blob: file,
      name: resolvePastedFilename(file, idx, collected.length),
    }));
  }

  authForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const entered = tokenInput.value.trim();
    if (!entered) {
      showToast("请输入访问口令", true);
      return;
    }
    authSubmitBtn.disabled = true;
    saveToken(entered);
    try {
      const info = await apiRequest("/api/info", { method: "GET" });
      tokenInput.value = "";
      showWorkspace(info);
      await refreshAll();
      showToast("验证成功，已连接");
    } catch (err) {
      if (err.status === 401) {
        saveToken("");
      } else {
        if (err.status === 429) {
          authMessage.textContent = err.message;
        }
        showToast(err.message || "连接失败", true);
      }
    } finally {
      authSubmitBtn.disabled = false;
    }
  });

  toggleTokenBtn.addEventListener("click", () => {
    const isPassword = tokenInput.type === "password";
    tokenInput.type = isPassword ? "text" : "password";
    toggleTokenBtn.textContent = isPassword ? "隐藏" : "显示";
  });

  themeToggleBtn.addEventListener("click", () => {
    const effective = loadStoredTheme() || getSystemTheme();
    const nextTheme = effective === "dark" ? "light" : "dark";
    saveTheme(nextTheme);
    applyTheme(nextTheme);
  });

  changeTokenBtn.addEventListener("click", () => {
    saveToken("");
    showAuthGate("已清除本地口令，请输入新的访问口令。");
  });

  selectFilesBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    fileInput.click();
  });

  dropZone.addEventListener("click", () => {
    fileInput.click();
  });

  dropZone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      fileInput.click();
    }
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      enqueueUploads(Array.from(fileInput.files));
    }
    fileInput.value = "";
  });

  dropZone.addEventListener("dragenter", (event) => {
    event.preventDefault();
    dragDepth += 1;
    dropZone.classList.add("drag-over");
  });

  dropZone.addEventListener("dragover", (event) => {
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = "copy";
    }
    dropZone.classList.add("drag-over");
  });

  dropZone.addEventListener("dragleave", (event) => {
    event.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) {
      dropZone.classList.remove("drag-over");
    }
  });

  dropZone.addEventListener("drop", (event) => {
    event.preventDefault();
    dragDepth = 0;
    dropZone.classList.remove("drag-over");
    if (event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files.length > 0) {
      enqueueUploads(Array.from(event.dataTransfer.files));
    }
  });

  window.addEventListener("dragover", (event) => {
    event.preventDefault();
  });

  window.addEventListener("drop", (event) => {
    event.preventDefault();
  });

  document.addEventListener("paste", (event) => {
    if (!currentToken || isReadOnly || workspaceSection.classList.contains("hidden")) {
      return;
    }
    const clipboardData = event.clipboardData;
    if (!clipboardData) {
      return;
    }
    const pastedFiles = extractClipboardFiles(clipboardData);
    if (pastedFiles.length === 0) {
      return;
    }
    event.preventDefault();
    enqueueUploads(pastedFiles);
    showToast(`已粘贴 ${pastedFiles.length} 个文件，开始上传`);
  });

  clearCompletedBtn.addEventListener("click", () => {
    for (const task of Array.from(transferTasks)) {
      if (task.state === "done") {
        transferTasks.delete(task);
        task.itemEl.remove();
      }
    }
    updateQueueVisibility();
  });

  qrImage.addEventListener("error", () => {
    if (currentAccessUrl) {
      qrImage.parentElement.classList.add("hidden");
      qrError.classList.remove("hidden");
    }
  });

  qrToggleBtn.addEventListener("click", () => {
    qrToggleManual = true;
    setQrCollapsed(!qrCollapsed);
  });

  qrIpSelect.addEventListener("change", () => {
    const nextIp = qrIpSelect.value;
    if (!nextIp) {
      return;
    }
    selectedLanIp = nextIp;
    updateQrDisplay("", "");
    showToast(`已切换二维码网卡 IP：${nextIp}`);
  });

  copyUrlBtn.addEventListener("click", () => {
    if (!currentAccessUrl) {
      return;
    }
    copyText(currentAccessUrl, copyUrlBtn);
  });

  viewListBtn.addEventListener("click", () => {
    saveFileView("list");
    applyFileViewMode("list", true);
  });

  viewGridBtn.addEventListener("click", () => {
    saveFileView("grid");
    applyFileViewMode("grid", true);
  });

  refreshFilesBtn.addEventListener("click", () => refreshFiles());

  fileSearchInput.addEventListener("input", () => {
    fileSearchQuery = fileSearchInput.value;
    renderFilteredFiles();
  });

  fileSortSelect.addEventListener("change", () => {
    fileSortMode = fileSortSelect.value || "newest";
    renderFilteredFiles();
  });

  selectAllFilesCheckbox.addEventListener("change", () => {
    const visibleFiles = getFilteredFiles();
    const shouldSelect = selectAllFilesCheckbox.checked;
    for (const fileMeta of visibleFiles) {
      if (shouldSelect) {
        selectedFileNames.add(fileMeta.name);
      } else {
        selectedFileNames.delete(fileMeta.name);
      }
    }
    renderFilteredFiles();
  });

  invertSelectionBtn.addEventListener("click", () => {
    const visibleFiles = getFilteredFiles();
    for (const fileMeta of visibleFiles) {
      if (selectedFileNames.has(fileMeta.name)) {
        selectedFileNames.delete(fileMeta.name);
      } else {
        selectedFileNames.add(fileMeta.name);
      }
    }
    renderFilteredFiles();
  });

  batchDeleteBtn.addEventListener("click", handleBatchDelete);
  downloadZipBtn.addEventListener("click", handleDownloadZip);

  previewCloseBtn.addEventListener("click", closePreviewModal);

  previewModal.addEventListener("click", (event) => {
    if (event.target === previewModal) {
      closePreviewModal();
    }
  });

  previewCopyBtn.addEventListener("click", () => {
    if (!previewCurrentText) {
      showToast("当前文件内容为空");
      return;
    }
    copyText(previewCurrentText, previewCopyBtn);
  });

  renameCloseBtn.addEventListener("click", closeRenameModal);
  renameCancelBtn.addEventListener("click", closeRenameModal);

  renameModal.addEventListener("click", (event) => {
    if (event.target === renameModal && !renamingFile) {
      closeRenameModal();
    }
  });

  renameForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (renamingFile || !renameSourceName || !currentToken) {
      return;
    }
    const nextName = renameInput.value.trim();
    if (!nextName) {
      renameError.textContent = "新文件名不能为空";
      renameError.classList.remove("hidden");
      renameInput.focus();
      return;
    }
    if (nextName === renameSourceName) {
      closeRenameModal();
      return;
    }

    renamingFile = true;
    renameSubmitBtn.disabled = true;
    renameCancelBtn.disabled = true;
    renameError.textContent = "";
    renameError.classList.add("hidden");

    const originalName = renameSourceName;
    try {
      const updated = await apiRequest(
        `/api/files/${encodeURIComponent(originalName)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ new_name: nextName }),
        }
      );
      const finalName = (updated && updated.name) || nextName;
      if (selectedFileNames.has(originalName)) {
        selectedFileNames.delete(originalName);
        selectedFileNames.add(finalName);
      }
      closeRenameModal();
      showToast(`已重命名为 ${finalName}`);
      await refreshFiles({ silent: true });
    } catch (err) {
      if (err.status === 401) {
        closeRenameModal();
        return;
      }
      renameError.textContent = (err && err.message) || "重命名失败";
      renameError.classList.remove("hidden");
      renameSubmitBtn.disabled = false;
      renameCancelBtn.disabled = false;
      renamingFile = false;
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      if (!renameModal.classList.contains("hidden") && !renamingFile) {
        closeRenameModal();
      } else if (!previewModal.classList.contains("hidden")) {
        closePreviewModal();
      }
    }
  });

  clipboardInput.addEventListener("input", updateByteCounter);
  clipboardInput.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      handleSend();
    }
  });

  clearInputBtn.addEventListener("click", () => {
    clipboardInput.value = "";
    updateByteCounter();
    clipboardInput.focus();
  });

  sendBtn.addEventListener("click", handleSend);
  clearClipboardBtn.addEventListener("click", handleClearClipboard);
  refreshBtn.addEventListener("click", () => refreshClipboard());
  window.addEventListener("beforeunload", stopRealtimeSync);

  initTheme();
  applyFileViewMode(loadStoredFileView(), false);
  updateByteCounter();
  extractUrlToken();
  connectAndLoad();
})();
