const CUSTOM_PRESETS_KEY = "product_studio_custom_presets_v1";
const INSPECT_STORAGE_KEY = "product_studio_inspect_v1";
const BLANK_IMG = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const MOBILE_MEDIA_QUERY = "(max-width: 768px)";
const BatchController = window.ProductStudioBatchController;
const overlayStack = window.ProductStudioOverlayStack.createOverlayStack({
  doc: document,
  win: window,
});

const BUTTON_VARIANT_CLASS = {
  primary: "btn btn-primary",
  danger: "btn btn-danger",
  secondary: "btn",
};

const ADVANCED_FIELD_CONTROLS = [
  { key: "model", id: "modelSelect" },
  { key: "quality", id: "qualitySelect" },
  { key: "concurrency", id: "concurrencySelect" },
  { key: "exportSize", id: "exportSizeSelect" },
  { key: "exportFormat", id: "exportFormatSelect" },
];

let customPresets = [];
let activePresetId = "aliexpress_white";
let isPromptEditorOpen = false;
let historyItems = [];
let historyLoadId = 0;
let inspectBg = "white";
let safeFrameOn = false;
let activeCompareView = null;
let activeDialogResolver = null;
let activeDialogMode = "confirm";
let pendingUndoAction = null;
let elapsedTickTimer = null;
let headerResizeObserver = null;

function isMobileViewport() {
  return typeof window.matchMedia === "function" && window.matchMedia(MOBILE_MEDIA_QUERY).matches;
}

function supportsFolderExport() {
  return Boolean(
    !isMobileViewport() &&
      window.isSecureContext &&
      typeof window.showDirectoryPicker === "function"
  );
}

function triggerAnchorDownload(url, exportFilename) {
  const link = document.createElement("a");
  link.href = url;
  link.download = exportFilename;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function verifyPreviewImageUrl(objectUrl, signal) {
  return new Promise((resolve, reject) => {
    if (signal && signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const probe = new Image();
    const cleanup = () => {
      probe.onload = null;
      probe.onerror = null;
      if (signal) signal.removeEventListener("abort", onAbort);
    };
    const onAbort = () => {
      cleanup();
      probe.src = "";
      reject(new DOMException("Aborted", "AbortError"));
    };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    probe.onload = () => {
      cleanup();
      if (probe.naturalWidth > 0) {
        resolve();
      } else {
        reject(new Error("Decoded preview has zero dimensions"));
      }
    };
    probe.onerror = () => {
      cleanup();
      reject(new Error("Browser failed to decode preview image"));
    };
    probe.src = objectUrl;
  });
}

async function fetchAndSaveZip(filenames) {
  const response = await fetch("/api/download-zip", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filenames }),
  });
  if (!response.ok) throw new Error("ZIP 打包失败，请稍后重试");
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  triggerAnchorDownload(url, `aliexpress_white_bg_${Date.now()}.zip`);
  URL.revokeObjectURL(url);
  showToast(`已打包下载 ${filenames.length} 张成品图`);
}

async function readImageResponse(response) {
  const data = await response.json().catch(() => ({}));
  return {
    ok: response.ok,
    status: response.status,
    data,
    retryAfterSeconds: response.headers?.get("Retry-After"),
  };
}

const batchController = BatchController.createBatchController({
  adapters: {
    supportsFolderExport,
    createObjectUrl: (blobOrFile) => URL.createObjectURL(blobOrFile),
    revokeObjectUrl: (url) => URL.revokeObjectURL(url),
    async fetchConfig() {
      const response = await fetch("/api/config");
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    },
    async saveGlobalDefaults(payload) {
      const response = await fetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      let data = {};
      try {
        data = await response.json();
      } catch {
        data = {};
      }
      if (!response.ok) {
        throw new Error(data.detail || `保存失败 (${response.status})`);
      }
      return data;
    },
    async refreshBalance() {
      const response = await fetch("/api/balance");
      if (!response.ok) return null;
      return response.json();
    },
    async fetchSourcePreview(item, signal) {
      const formData = new FormData();
      formData.append("file", item.file, item.name || "image.heic");
      const response = await fetch("/api/preview", {
        method: "POST",
        body: formData,
        signal,
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      return response.blob();
    },
    verifyPreviewUrl: verifyPreviewImageUrl,
    async generateImage({ file, prompt, settings }) {
      const formData = new FormData();
      formData.append("file", file, file.name || "image.png");
      formData.append("prompt", prompt);
      formData.append("model", settings.model);
      formData.append("quality", settings.quality);
      formData.append("size", "auto");
      formData.append("export_size", settings.exportSize);
      formData.append("export_format", settings.exportFormat);
      return readImageResponse(await fetch("/api/generate", {
        method: "POST",
        body: formData,
      }));
    },
    async refineImage(payload) {
      return readImageResponse(await fetch("/api/refine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }));
    },
    pickDirectory: () =>
      window.showDirectoryPicker({
        id: "product-studio-export",
        mode: "readwrite",
      }),
    async fetchExportBlob(item) {
      const response = await fetch(item.result.url);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.blob();
    },
    exportZip: fetchAndSaveZip,
    downloadSingle: triggerAnchorDownload,
  },
});

function syncHeaderHeight() {
  const headerEl = document.getElementById("studioHeader");
  if (!headerEl) return;
  document.documentElement.style.setProperty("--header-height", `${headerEl.offsetHeight}px`);
}

function escapeHtml(str) {
  return String(str).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function formatResetTime(isoString, timezoneName) {
  if (!isoString) return "-";
  const parsed = new Date(isoString);
  if (Number.isNaN(parsed.getTime())) return isoString;
  const targetTz = timezoneName || "UTC";
  try {
    return `${parsed.toLocaleString(undefined, { timeZone: targetTz })} (${targetTz})`;
  } catch {
    return `${parsed.toISOString()} (${targetTz})`;
  }
}

function guardGenerationAllowed() {
  const snap = batchController.getSnapshot();
  if (!snap.generationDisabled) return true;
  showToast((snap.balance && snap.balance.disabled_reason) || "余额低于阈值，已禁用生图");
  return false;
}

function openAppDialog({
  title,
  message,
  detail = "",
  mode = "confirm",
  defaultValue = "",
  confirmLabel = "确认",
  confirmVariant = "primary",
}) {
  return new Promise((resolve) => {
    activeDialogResolver = resolve;
    activeDialogMode = mode;

    document.getElementById("appDialogTitle").textContent = title;
    document.getElementById("appDialogMessage").textContent = message;

    const detailEl = document.getElementById("appDialogDetail");
    detailEl.hidden = !detail;
    detailEl.textContent = detail;

    const inputWrap = document.getElementById("appDialogInputWrap");
    const inputEl = document.getElementById("appDialogInput");
    inputWrap.hidden = mode !== "prompt";
    inputEl.value = defaultValue;

    const confirmBtn = document.getElementById("appDialogConfirmBtn");
    confirmBtn.textContent = confirmLabel;
    confirmBtn.className =
      confirmVariant === "danger" ? "btn btn-sm btn-danger" : "btn btn-sm btn-primary";

    const dialog = document.getElementById("appDialog");
    dialog.classList.add("open");
    overlayStack.open({
      id: "app-dialog",
      container: dialog,
      initialFocus: () => {
        if (mode === "prompt") {
          inputEl.focus();
          inputEl.select();
          return inputEl;
        }
        return confirmBtn;
      },
      onDismiss: () => resolveAppDialog(null),
      onKeyDown: (event) => {
        if (event.key === "Enter" && activeDialogMode === "prompt") {
          event.preventDefault();
          confirmAppDialog();
          return true;
        }
        return false;
      },
    });
  });
}

function confirmAppDialog() {
  if (activeDialogMode === "prompt") {
    const val = document.getElementById("appDialogInput").value.trim();
    if (!val) {
      showToast("请输入场景预设名称");
      document.getElementById("appDialogInput").focus();
      return;
    }
    resolveAppDialog(val);
  } else {
    resolveAppDialog(true);
  }
}

function resolveAppDialog(result) {
  const dialog = document.getElementById("appDialog");
  dialog.classList.remove("open");
  const resolver = activeDialogResolver;
  activeDialogResolver = null;
  overlayStack.close("app-dialog");
  if (resolver) resolver(result);
}

function showToast(message, options = {}) {
  const toastEl = document.getElementById("toast");
  const textEl = document.getElementById("toastText");
  const actionBtn = document.getElementById("toastActionBtn");
  textEl.textContent = message;
  pendingUndoAction = typeof options.onAction === "function" ? options.onAction : null;

  if (options.actionLabel && pendingUndoAction) {
    actionBtn.textContent = options.actionLabel;
    actionBtn.hidden = false;
    actionBtn.onclick = () => {
      const fn = pendingUndoAction;
      pendingUndoAction = null;
      toastEl.classList.remove("show");
      actionBtn.hidden = true;
      clearTimeout(showToast.timer);
      if (fn) fn();
    };
  } else {
    actionBtn.hidden = true;
    actionBtn.onclick = null;
  }

  toastEl.classList.add("show");
  clearTimeout(showToast.timer);
  const duration = options.duration || (pendingUndoAction ? 5000 : 2800);
  showToast.timer = setTimeout(() => {
    toastEl.classList.remove("show");
    pendingUndoAction = null;
  }, duration);
}

function setInspectBg(bg) {
  if (!["white", "checker", "dark"].includes(bg)) return;
  inspectBg = bg;
  document.body.dataset.inspectBg = bg;
  document.getElementById("sliderStage").dataset.inspectBg = bg;
  document.querySelectorAll(".seg-btn[data-bg]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.bg === bg);
  });
  saveInspectPreferences();
}

function toggleSafeFrame() {
  safeFrameOn = !safeFrameOn;
  const state = safeFrameOn ? "on" : "off";
  document.body.dataset.safeFrame = state;
  document.getElementById("sliderStage").dataset.safeFrame = state;
  ["safeFrameToggle", "historySafeFrameToggle", "modalSafeFrameToggle"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.setAttribute("aria-pressed", safeFrameOn ? "true" : "false");
  });
  saveInspectPreferences();
}

function loadInspectPreferences() {
  try {
    const raw = localStorage.getItem(INSPECT_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (parsed.bg) setInspectBg(parsed.bg);
    if (parsed.safeFrame) {
      safeFrameOn = false;
      toggleSafeFrame();
    }
  } catch {}
}

function saveInspectPreferences() {
  try {
    localStorage.setItem(
      INSPECT_STORAGE_KEY,
      JSON.stringify({ bg: inspectBg, safeFrame: safeFrameOn })
    );
  } catch {}
}

function togglePromptSize() {
  const textarea = document.getElementById("promptInput");
  const btn = document.getElementById("togglePromptSizeBtn");
  const expanded = textarea.classList.toggle("expanded");
  btn.textContent = expanded ? "收起高度" : "展开高度";
  btn.setAttribute("aria-expanded", expanded ? "true" : "false");
}

function setPromptEditorOpen(nextOpen, { focus = false } = {}) {
  isPromptEditorOpen = Boolean(nextOpen);
  const shell = document.getElementById("promptDisclosure");
  const toggleBtn = document.getElementById("promptDisclosureToggle");
  const body = document.getElementById("promptEditorBody");
  if (shell) shell.classList.toggle("is-open", isPromptEditorOpen);
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", isPromptEditorOpen ? "true" : "false");
  if (body) body.hidden = !isPromptEditorOpen;
  syncPromptEditorState();
  if (isPromptEditorOpen && focus) {
    requestAnimationFrame(() => {
      const input = document.getElementById("promptInput");
      if (input) input.focus();
    });
  }
}

function togglePromptEditor() {
  setPromptEditorOpen(!isPromptEditorOpen);
}

function requireNonEmptyPrompt(emptyMessage) {
  const promptText = document.getElementById("promptInput").value.trim();
  if (!promptText) {
    showToast(emptyMessage);
    setPromptEditorOpen(true, { focus: true });
    return "";
  }
  return promptText;
}

function applyActionButtonState(button, { className, disabled, label }) {
  if (!button) return;
  button.className = className;
  button.disabled = disabled;
  button.textContent = label;
}

function renderBalancePopover(nextBalance) {
  const listEl = document.getElementById("balancePopoverList");
  if (!nextBalance || !nextBalance.configured) {
    listEl.innerHTML = `<dt>状态</dt><dd>${escapeHtml(
      (nextBalance && nextBalance.disabled_reason) || "未检测到 API_KEY"
    )}</dd>`;
    return;
  }
  const rows = [
    ["当前账期", `${nextBalance.billing_month} (${nextBalance.timezone || "UTC"})`],
    [
      "本月已用",
      `${BatchController.formatUsd(nextBalance.used_usd, 3)} / ${BatchController.formatUsd(
        nextBalance.monthly_budget_usd,
        2
      )}`,
    ],
    ["累计调用", `${nextBalance.request_count || 0} 次`],
    [
      "预警 / 禁用阈值",
      `${BatchController.formatUsd(nextBalance.warn_threshold_usd, 2)} / ${BatchController.formatUsd(
        nextBalance.disable_threshold_usd,
        2
      )}`,
    ],
    ["下次重置", formatResetTime(nextBalance.next_reset_at, nextBalance.timezone)],
  ];
  if (nextBalance.offset_used_usd > 0) {
    rows.splice(2, 0, [
      "外部校准偏移",
      BatchController.formatUsd(nextBalance.offset_used_usd, 2),
    ]);
  }
  listEl.innerHTML = rows
    .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`)
    .join("");
}

function toggleBalancePopover(forceOpen) {
  const btn = document.getElementById("balanceStatus");
  const pop = document.getElementById("balancePopover");
  const backdrop = document.getElementById("balanceBackdrop");
  const wasOpen = !pop.hidden;
  const nextOpen = typeof forceOpen === "boolean" ? forceOpen : pop.hidden;
  pop.hidden = !nextOpen;
  if (backdrop) backdrop.hidden = !nextOpen;
  btn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
  const isMobileSheet = nextOpen && isMobileViewport();
  pop.setAttribute("role", isMobileSheet ? "dialog" : "region");
  if (isMobileSheet) {
    pop.setAttribute("aria-modal", "true");
  } else {
    pop.removeAttribute("aria-modal");
  }
  if (nextOpen) {
    overlayStack.open({
      id: "balance-sheet",
      container: pop,
      returnFocus: btn,
      initialFocus: () =>
        isMobileViewport() ? document.getElementById("closeBalanceSheetBtn") : null,
      lockScroll: () => isMobileViewport(),
      trapTab: () => isMobileViewport(),
      restoreFocus: () => isMobileViewport(),
      onDismiss: () => toggleBalancePopover(false),
    });
  } else if (wasOpen || overlayStack.has("balance-sheet")) {
    overlayStack.close("balance-sheet");
  } else {
    overlayStack.syncScrollLock();
  }
}

function renderBalance(nextBalance) {
  if (!nextBalance || typeof nextBalance !== "object") return;
  const pillEl = document.getElementById("balanceStatus");
  const pillTextEl = document.getElementById("balanceStatusText");
  const compactTextEl = document.getElementById("balanceStatusCompact");
  const bannerEl = document.getElementById("balanceBanner");
  const bannerTextEl = document.getElementById("balanceBannerText");

  renderBalancePopover(nextBalance);
  if (compactTextEl) {
    compactTextEl.textContent = BatchController.formatCompactBalanceLabel(nextBalance);
  }

  if (!nextBalance.configured) {
    pillEl.className = "pill balance-pill err";
    pillTextEl.textContent = "未配置 API_KEY";
    bannerEl.classList.remove("show");
    syncHeaderHeight();
    return;
  }

  const remaining = BatchController.formatUsd(nextBalance.remaining_usd, 2);
  const budget = BatchController.formatUsd(nextBalance.monthly_budget_usd, 2);
  const disableThreshold = BatchController.formatUsd(nextBalance.disable_threshold_usd, 2);

  if (nextBalance.disabled || nextBalance.status === "disabled") {
    pillEl.className = "pill balance-pill err";
    pillTextEl.textContent = `余额不足 ${remaining}（已禁用）`;
    bannerTextEl.innerHTML =
      `<strong>生图功能已暂停：</strong>${escapeHtml(
        nextBalance.disabled_reason ||
          `当前估算余额 ${remaining} 已触及禁用阈值 ${disableThreshold}。`
      )}` + `<span>历史记录浏览与图片 / ZIP 下载仍可正常使用。</span>`;
    bannerEl.classList.add("show");
  } else if (nextBalance.status === "warn") {
    pillEl.className = "pill balance-pill warn";
    pillTextEl.textContent = `余额 ${remaining} / ${budget}`;
    bannerEl.classList.remove("show");
  } else {
    pillEl.className = "pill balance-pill ok";
    pillTextEl.textContent = `余额 ${remaining} / ${budget}`;
    bannerEl.classList.remove("show");
  }
  syncHeaderHeight();
}

function loadCustomPresets() {
  try {
    const saved = localStorage.getItem(CUSTOM_PRESETS_KEY);
    customPresets = saved ? JSON.parse(saved) : [];
  } catch {
    customPresets = [];
  }
}

function saveCustomPresetsToStorage() {
  localStorage.setItem(CUSTOM_PRESETS_KEY, JSON.stringify(customPresets));
}

function getAllPresets() {
  return [...batchController.getSnapshot().builtInPresets, ...customPresets];
}

function getActivePreset() {
  return getAllPresets().find((item) => item.id === activePresetId) || null;
}

function renderPresets() {
  const container = document.getElementById("presetGrid");
  container.innerHTML = "";
  for (const preset of getAllPresets()) {
    const wrapper = document.createElement("div");
    wrapper.className = "preset-item" + (preset.custom ? " is-custom" : "");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "preset-card" + (preset.id === activePresetId ? " active" : "");
    btn.setAttribute("aria-pressed", preset.id === activePresetId ? "true" : "false");
    btn.onclick = () => selectPreset(preset.id);

    const nameEl = document.createElement("span");
    nameEl.className = "preset-card-name";
    nameEl.textContent = preset.name;
    btn.appendChild(nameEl);

    if (preset.tag) {
      const tagEl = document.createElement("span");
      tagEl.className = "preset-card-tag";
      tagEl.textContent = preset.tag;
      btn.appendChild(tagEl);
    }

    if (preset.description) {
      const descEl = document.createElement("span");
      descEl.className = "preset-card-desc";
      descEl.textContent = preset.description;
      btn.appendChild(descEl);
    }

    wrapper.appendChild(btn);

    if (preset.custom) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "preset-del-btn";
      delBtn.setAttribute("aria-label", `删除场景预设 ${preset.name}`);
      delBtn.title = "删除场景预设";
      delBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;
      delBtn.onclick = () => deleteCustomPreset(preset);
      wrapper.appendChild(delBtn);
    }

    container.appendChild(wrapper);
  }
}

function deleteCustomPreset(preset) {
  const prevList = [...customPresets];
  const prevActive = activePresetId;
  const builtIns = batchController.getSnapshot().builtInPresets;
  customPresets = customPresets.filter((item) => item.id !== preset.id);
  saveCustomPresetsToStorage();
  if (activePresetId === preset.id && builtIns.length) {
    applyPresetImmediate(builtIns[0]);
  } else {
    renderPresets();
  }
  showToast(`已删除场景预设“${preset.name}”`, {
    actionLabel: "撤销",
    onAction: () => {
      customPresets = prevList;
      saveCustomPresetsToStorage();
      activePresetId = prevActive;
      renderPresets();
      syncPromptEditorState();
      showToast("已恢复场景预设");
    },
  });
}

function applyPresetImmediate(found) {
  activePresetId = found.id;
  document.getElementById("promptInput").value = found.prompt;
  document.getElementById("activePresetDesc").textContent =
    found.description || "可直接修改下方提示词或输入自定义要求";
  syncPromptEditorState();
  renderPresets();
}

async function selectPreset(presetId, options = {}) {
  const found = getAllPresets().find((item) => item.id === presetId);
  if (!found) return;
  if (!options.force && found.id !== activePresetId) {
    const active = getActivePreset();
    const currentText = document.getElementById("promptInput").value;
    if (active && BatchController.isPromptModified(currentText, active.prompt)) {
      const confirmed = await openAppDialog({
        title: "覆盖已修改的提示词？",
        message: `你修改了当前提示词，切换到“${found.name}”将覆盖已编辑的内容。`,
        confirmLabel: "覆盖并切换",
      });
      if (!confirmed) return;
    }
  }
  applyPresetImmediate(found);
}

function resetPromptToPreset() {
  const found = getActivePreset();
  if (!found) return;
  applyPresetImmediate(found);
  showToast("已恢复当前场景默认提示词");
}

async function saveCustomPreset() {
  const text = requireNonEmptyPrompt("提示词不能为空");
  if (!text) return;
  const name = await openAppDialog({
    title: "保存为场景预设",
    message: "给当前提示词起一个便于识别的名称，后续可一键复用：",
    mode: "prompt",
    defaultValue: "我的白底预设",
    confirmLabel: "保存预设",
  });
  if (!name) return;
  const newPreset = {
    id: "custom_" + Date.now(),
    name,
    tag: "自定义预设",
    description: text.slice(0, 64) + (text.length > 64 ? "…" : ""),
    prompt: text,
    custom: true,
  };
  customPresets.push(newPreset);
  saveCustomPresetsToStorage();
  activePresetId = newPreset.id;
  document.getElementById("activePresetDesc").textContent = newPreset.description;
  renderPresets();
  syncPromptEditorState();
  showToast(`已保存场景预设“${name}”`);
}

function syncPromptEditorState() {
  const text = document.getElementById("promptInput").value;
  const activePreset = getActivePreset();
  const disclosureState = BatchController.computePromptDisclosureState({
    isOpen: isPromptEditorOpen,
    currentText: text,
    presetPrompt: activePreset ? activePreset.prompt : "",
    presetName: activePreset ? activePreset.name : "",
  });
  document.getElementById("promptSummaryPreset").textContent = disclosureState.summaryPresetName;
  document.getElementById("promptDisclosureAction").textContent = disclosureState.toggleActionLabel;
  document.getElementById("promptModifiedBadge").hidden = !disclosureState.isModified;
  document.getElementById("resetPromptBtn").disabled = !disclosureState.isModified || !activePreset;
}

function renderModelOptions(modelSelect, models, selectedModelId) {
  modelSelect.innerHTML = "";
  for (const modelInfo of models || []) {
    const option = document.createElement("option");
    option.value = modelInfo.id;
    option.textContent = modelInfo.label;
    if (modelInfo.id === selectedModelId) option.selected = true;
    modelSelect.appendChild(option);
  }
}

function renderAdvancedSettings(snapshot) {
  for (const field of ADVANCED_FIELD_CONTROLS) {
    const el = document.getElementById(field.id);
    if (!el) continue;
    const targetValue = String(snapshot.settings[field.key]);
    if (field.key === "model") {
      const exists = Array.from(el.options).some((opt) => opt.value === targetValue);
      if (!exists) continue;
    }
    if (el.value !== targetValue) {
      el.value = targetValue;
    }
  }

  const qualitySelect = document.getElementById("qualitySelect");
  if (qualitySelect) {
    for (const option of qualitySelect.options) {
      const nextLabel = snapshot.qualityOptionLabels[option.value];
      if (nextLabel) option.textContent = nextLabel;
    }
  }

  const drawerState = snapshot.advancedDrawerState;
  document.getElementById("advancedDirtyDot").hidden = !drawerState.hasUnsavedChanges;
  document
    .getElementById("advancedSettingsBtn")
    .classList.toggle("has-custom", drawerState.hasUnsavedChanges);

  const saveBtn = document.getElementById("saveGlobalDefaultsBtn");
  saveBtn.disabled = !drawerState.canSaveGlobalDefaults;
  saveBtn.textContent = snapshot.isSavingGlobalDefaults ? "保存中..." : "设为全局默认";

  document.getElementById("revertGlobalDefaultsBtn").disabled = !drawerState.canRevertToGlobal;
  document.getElementById("resetFactoryDefaultsBtn").disabled = !drawerState.canResetToFactory;

  const summaryBtn = document.getElementById("paramSummaryBtn");
  if (summaryBtn) {
    summaryBtn.textContent = snapshot.paramSummaryText;
  }
}

function revertToGlobalDefaults() {
  batchController.revertToGlobalDefaults();
  showToast("已撤销本次修改，恢复为全局默认");
}

function resetToFactoryDefaults() {
  batchController.resetToFactoryDefaults();
  showToast("已恢复为出厂默认（点击「设为全局默认」可同步到服务端）");
}

async function saveAsGlobalDefaults() {
  const result = await batchController.saveGlobalDefaults();
  if (result.skipped) return;
  if (result.ok) {
    showToast("已设为全局默认，对所有浏览器生效");
  } else {
    showToast(result.message || "保存全局默认失败，请稍后重试");
  }
}

function openAdvancedDrawer() {
  const returnFocus = document.activeElement;
  toggleBalancePopover(false);
  document.getElementById("advancedDrawerBackdrop").classList.add("open");
  overlayStack.open({
    id: "advanced-drawer",
    container: document.getElementById("advancedDrawer"),
    returnFocus,
    initialFocus: () => document.getElementById("closeAdvancedBtn"),
    onDismiss: () => closeAdvancedDrawer(),
  });
}

function closeAdvancedDrawer() {
  const backdrop = document.getElementById("advancedDrawerBackdrop");
  if (!backdrop.classList.contains("open")) return;
  backdrop.classList.remove("open");
  overlayStack.close("advanced-drawer");
}

function setGatewayError(message) {
  const statusEl = document.getElementById("gatewayStatus");
  if (!message) {
    statusEl.hidden = true;
    return;
  }
  statusEl.className = "pill err";
  statusEl.innerHTML = `<span class="dot" aria-hidden="true"></span>${escapeHtml(message)}`;
  statusEl.hidden = false;
}

async function initApp() {
  loadCustomPresets();
  const initBanner = document.getElementById("initErrorBanner");
  initBanner.hidden = true;
  const result = await batchController.loadConfig();
  const snap = batchController.getSnapshot();
  if (result.ok) {
    renderModelOptions(document.getElementById("modelSelect"), snap.modelCatalog, snap.settings.model);
    renderAdvancedSettings(snap);
    setGatewayError(snap.apiConfigured ? "" : "未检测到 API_KEY");
    if (snap.balance) {
      renderBalance(snap.balance);
    }
    if (snap.builtInPresets.length > 0) {
      applyPresetImmediate(snap.builtInPresets[0]);
    }
  } else {
    setGatewayError("后端连接失败");
    const balanceEl = document.getElementById("balanceStatus");
    balanceEl.className = "pill balance-pill err";
    document.getElementById("balanceStatusText").textContent = "余额读取失败";
    const compactTextEl = document.getElementById("balanceStatusCompact");
    if (compactTextEl) compactTextEl.textContent = "异常";
    document.getElementById("initErrorText").textContent =
      "无法连接到后端服务（请确认本地服务已启动并已完成访问验证），预设场景与预算暂不可用。";
    initBanner.hidden = false;
  }
  syncHeaderHeight();
}

function handleSourcePreviewImageError(uid) {
  batchController.markPreviewError(uid);
}

function addFiles(fileList) {
  const result = batchController.addFiles(fileList);
  if (!result.added.length) {
    showToast("请选择有效的图片文件（JPG / PNG / WEBP / HEIC）");
    return;
  }
  showToast(`已加入 ${result.added.length} 张图片`);
}

function getStatusBadgeInfo(item) {
  if (item.status === "running") {
    const sec = item.startedAt ? Math.max(0, Math.floor((Date.now() - item.startedAt) / 1000)) : 0;
    return [`生成中 ${sec}s`, "badge-running"];
  }
  if (item.status === "done") return ["已完成", "badge-done"];
  if (item.status === "error") return ["失败", "badge-error"];
  return ["待生成", "badge-pending"];
}

function buildCardInnerHtml(item, generationDisabled) {
  const [badgeText, badgeClass] = getStatusBadgeInfo(item);
  const hasSourcePreview = BatchController.hasReadySourcePreview(item);

  let sourceHtml = "";
  if (hasSourcePreview) {
    sourceHtml = `<img src="${item.previewUrl}" alt="${escapeHtml(
      item.name
    )} 原图" onerror="handleSourcePreviewImageError('${item.uid}')" />`;
  } else if (item.previewStatus === "loading") {
    sourceHtml = `<div class="placeholder-state"><div class="spinner"></div><span>原图预览解析中...</span></div>`;
  } else {
    sourceHtml = `<div class="placeholder-state"><span>原图预览不可用</span><span>仍可尝试生成</span></div>`;
  }

  let resultHtml = "";
  if (item.status === "done" && item.result) {
    resultHtml = `
      <button type="button" class="img-pane-trigger" data-compare-entry="image" aria-label="打开 ${escapeHtml(
        item.name
      )} 原图与白底成品对比" onclick="openCompareModal('${item.uid}', this)">
        <img src="${item.result.url}?t=${item.result.created_at}" alt="${escapeHtml(
      item.name
    )} 白底成品" />
        <span class="safe-frame-guide" aria-hidden="true"></span>
        <span class="pane-label">白底成品</span>
      </button>
    `;
  } else if (item.status === "running") {
    const sec = item.startedAt ? Math.max(0, Math.floor((Date.now() - item.startedAt) / 1000)) : 0;
    resultHtml = `<div class="placeholder-state"><div class="spinner"></div><span>棚拍白底生成中（${sec}s）...</span></div>`;
  } else if (item.status === "error") {
    resultHtml = `<div class="placeholder-state"><span style="color:var(--danger);font-weight:700;">生成失败</span><span>可点击下方重试</span></div>`;
  } else {
    resultHtml = `<div class="placeholder-state"><span>等待开始</span></div>`;
  }

  let metaHtml = "";
  if (item.result) {
    metaHtml = `<div>成品：${escapeHtml(BatchController.formatResultSummary(item.result))}</div>`;
  } else if (item.error) {
    metaHtml = `<div class="error-msg">${escapeHtml(item.error)}</div>`;
  } else {
    metaHtml = `<div>原图大小：${(item.file.size / 1024).toFixed(1)} KB</div>`;
  }

  return `
    <div class="item-header">
      <span class="item-title" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</span>
      <span class="badge ${badgeClass}">${badgeText}</span>
    </div>
    <div class="compare-pair">
      <div class="img-pane source-pane">
        ${sourceHtml}
        <span class="pane-label">原图</span>
      </div>
      <div class="img-pane result-pane">
        ${resultHtml}
      </div>
    </div>
    <div class="item-meta">${metaHtml}</div>
    <div class="item-footer">
      <div class="item-footer-group">
        ${
          item.status === "done" && item.result
            ? `<button class="btn btn-sm" type="button" data-compare-entry="compare" onclick="openCompareModal('${item.uid}', this)">${
                hasSourcePreview ? "滑块对比" : "质检大图"
              }</button>${
                item.result.id
                  ? `<button class="btn btn-sm" type="button" data-compare-entry="refine" onclick="openCompareModal('${item.uid}', this)">微调</button>`
                  : ""
              }`
            : ""
        }
        <button class="btn btn-sm" type="button" data-role="single-run" onclick="runSingleItem('${
          item.uid
        }')" ${item.status === "running" || generationDisabled ? "disabled" : ""}>${
    item.result ? "重生成" : "单张生成"
  }</button>
      </div>
      <div class="item-footer-group">
        ${
          item.result
            ? `<a class="btn btn-sm btn-primary" href="${
                item.result.url
              }" download="${escapeHtml(BatchController.deriveExportFilename(item.result))}">下载</a>`
            : ""
        }
        <button class="btn btn-sm btn-subtle-danger" type="button" onclick="removeItem('${
          item.uid
        }')" ${item.status === "running" ? "disabled" : ""}>移除</button>
      </div>
    </div>
  `;
}

function createCardElement(item, generationDisabled) {
  const card = document.createElement("article");
  card.className = "item-card";
  card.dataset.uid = item.uid;
  card.innerHTML = buildCardInnerHtml(item, generationDisabled);
  return card;
}

function patchCardElement(item, generationDisabled) {
  const card = document.querySelector(`.item-card[data-uid="${item.uid}"]`);
  if (card) {
    const focused = document.activeElement;
    const compareEntry = card.contains(focused) ? focused.dataset.compareEntry : null;
    card.innerHTML = buildCardInnerHtml(item, generationDisabled);
    if (compareEntry) {
      card.querySelector(`[data-compare-entry="${compareEntry}"]`)?.focus({ preventScroll: true });
    }
  } else {
    document.getElementById("cardGrid").appendChild(createCardElement(item, generationDisabled));
  }
}

function renderCardGrid(snapshot) {
  const grid = document.getElementById("cardGrid");
  grid.innerHTML = "";
  for (const item of snapshot.items) {
    grid.appendChild(createCardElement(item, snapshot.generationDisabled));
  }
}

function updateAllCardButtons(snapshot) {
  for (const item of snapshot.items) {
    const btn = document.querySelector(
      `.item-card[data-uid="${item.uid}"] button[data-role="single-run"]`
    );
    if (btn) btn.disabled = item.status === "running" || snapshot.generationDisabled;
  }
}

function syncRunningTimer(snapshot) {
  const hasRunning = snapshot.counts.runningCount > 0;
  if (hasRunning && !elapsedTickTimer) {
    elapsedTickTimer = setInterval(() => {
      const currentSnap = batchController.getSnapshot();
      for (const item of currentSnap.items) {
        if (item.status !== "running" || !item.startedAt) continue;
        const sec = Math.max(0, Math.floor((Date.now() - item.startedAt) / 1000));
        const card = document.querySelector(`.item-card[data-uid="${item.uid}"]`);
        if (!card) continue;
        const badge = card.querySelector(".badge-running");
        if (badge) badge.textContent = `生成中 ${sec}s`;
        const hint = card.querySelector(".result-pane .placeholder-state span");
        if (hint) hint.textContent = `棚拍白底生成中（${sec}s）...`;
      }
    }, 1000);
  } else if (!hasRunning && elapsedTickTimer) {
    clearInterval(elapsedTickTimer);
    elapsedTickTimer = null;
  }
}

function renderToolbarAndDock(snapshot) {
  const dropzone = document.getElementById("dropzone");
  const toolbar = document.getElementById("toolbar");
  const runBtn = document.getElementById("runBatchBtn");
  const { total, doneCount, runningCount, errorCount, nextChargeCount } = snapshot.counts;

  if (total > 0) {
    dropzone.classList.add("compact");
    toolbar.style.display = "flex";
  } else {
    dropzone.classList.remove("compact");
    toolbar.style.display = "none";
  }

  const estUsd = snapshot.estimatedBatchCostUsd;
  const estHtml =
    nextChargeCount > 0 && estUsd !== null
      ? `<span class="estimate-pill" title="按所选模型与画质估算">预计约 ${BatchController.formatUsd(
          estUsd,
          2
        )}（${nextChargeCount} 张）</span>`
      : "";

  document.getElementById("statsText").innerHTML =
    `<span>共 <strong>${total}</strong> 张</span>` +
    `<span>已完成 <strong style="color:var(--success)">${doneCount}</strong></span>` +
    (runningCount
      ? `<span>处理中 <strong style="color:var(--accent)">${runningCount}</strong></span>`
      : "") +
    (errorCount
      ? `<span>失败 <strong style="color:var(--danger)">${errorCount}</strong></span>`
      : "") +
    estHtml;

  const percent = total ? Math.round(((doneCount + errorCount) / total) * 100) : 0;
  const progressEl = document.getElementById("progressBar");
  progressEl.style.width = `${percent}%`;
  progressEl.classList.toggle("complete", total > 0 && doneCount === total);

  const { toolbarState } = snapshot;
  const exportSplitWrap = document.getElementById("exportSplitWrap");
  const batchExportBtn = document.getElementById("batchExportBtn");
  const exportMenuBtn = document.getElementById("exportMenuBtn");
  const mobileRunBtn = document.getElementById("mobileRunBatchBtn");
  const mobileExportBtn = document.getElementById("mobileBatchExportBtn");
  const exportVariantClass =
    BUTTON_VARIANT_CLASS[toolbarState.exportButton.variant] || "btn";
  const exportLabel =
    snapshot.isExporting && snapshot.exportProgressText
      ? snapshot.exportProgressText
      : toolbarState.exportButton.label;

  applyActionButtonState(batchExportBtn, {
    className: exportVariantClass,
    disabled: toolbarState.exportButton.disabled,
    label: exportLabel,
  });

  if (exportSplitWrap && exportMenuBtn) {
    exportMenuBtn.hidden = !toolbarState.exportSplitVisible;
    exportMenuBtn.disabled = toolbarState.exportSplitDisabled;
    exportMenuBtn.className = `${exportVariantClass} split-btn-toggle`;
    exportSplitWrap.classList.toggle("has-split", toolbarState.exportSplitVisible);
    if (!toolbarState.exportSplitVisible || toolbarState.exportSplitDisabled) {
      toggleExportMenu(false);
    }
  }

  const retryFailedBtn = document.getElementById("retryFailedBtn");
  retryFailedBtn.style.display = toolbarState.retryFailedVisible ? "inline-flex" : "none";
  retryFailedBtn.disabled = snapshot.generationDisabled;

  const runVariantClass = BUTTON_VARIANT_CLASS[toolbarState.runButton.variant] || "btn";
  applyActionButtonState(runBtn, {
    className: `${runVariantClass} toolbar-primary-action`,
    disabled: toolbarState.runButton.disabled,
    label: toolbarState.runButton.label,
  });
  applyActionButtonState(mobileRunBtn, {
    className: runVariantClass,
    disabled: toolbarState.runButton.disabled,
    label: toolbarState.runButton.label,
  });
  applyActionButtonState(mobileExportBtn, {
    className: exportVariantClass,
    disabled: toolbarState.exportButton.disabled,
    label: exportLabel,
  });

  const dock = document.getElementById("mobileActionDock");
  if (dock) {
    dock.hidden = !snapshot.mobileDockState.visible;
    document.body.classList.toggle("has-mobile-dock", snapshot.mobileDockState.visible);
  }
  syncRunningTimer(snapshot);
}

function handleControllerChange(snapshot, event) {
  if (event.type === "items_added" && event.detail && Array.isArray(event.detail.uids)) {
    const grid = document.getElementById("cardGrid");
    for (const uid of event.detail.uids) {
      const item = snapshot.items.find((entry) => entry.uid === uid);
      if (item) grid.appendChild(createCardElement(item, snapshot.generationDisabled));
    }
  } else if (event.type === "item_removed" && event.detail) {
    const card = document.querySelector(`.item-card[data-uid="${event.detail.uid}"]`);
    if (card) card.remove();
  } else if (
    event.type === "items_restored" ||
    event.type === "batch_cleared" ||
    event.type === "items_reset"
  ) {
    renderCardGrid(snapshot);
  } else if (event.type === "item" && event.detail) {
    const item = snapshot.items.find((entry) => entry.uid === event.detail.uid);
    if (item) {
      patchCardElement(item, snapshot.generationDisabled);
      if (
        activeCompareView?.batchItemUid === item.uid &&
        item.status === "done"
      ) {
        if (event.detail.reason === "revision_selected") renderCompareModalForBatch(item);
        if (event.detail.reason === "revisions_synced") refreshCompareRevisions(item.revisions);
        if (event.detail.reason === "preview_ready") {
          activeCompareView.sourceUrl = item.previewUrl;
          renderCompareReference(activeCompareView.reference);
        }
      }
    }
  } else if (
    event.type === "refinement_started" || event.type === "refinement_finished"
  ) {
    const { rootId, revision, refineError } = event.detail;
    if (activeCompareView?.rootId === rootId) renderRefinementStatus();
    if (revision) {
      showToast("微调完成，已生成新版本");
      updateHistoryRevision(rootId, revision);
      void loadHistory({ background: true });
    } else if (refineError) {
      showToast(`微调失败：${refineError}`);
    }
  } else if (event.type === "balance") {
    renderBalance(snapshot.balance);
    updateAllCardButtons(snapshot);
    if (activeCompareView?.onSelectRevision) updateRefinementSubmit();
  }

  renderAdvancedSettings(snapshot);
  renderToolbarAndDock(snapshot);
}

batchController.subscribe(handleControllerChange);

function removeItem(uid) {
  const removedHandle = batchController.removeItem(uid);
  if (!removedHandle) return;

  const revokeTimer = setTimeout(() => {
    removedHandle.disposePreview();
  }, 6000);

  showToast(`已移除“${removedHandle.item.name}”`, {
    actionLabel: "撤销",
    onAction: () => {
      clearTimeout(revokeTimer);
      batchController.restoreItem(removedHandle.item, removedHandle.index);
      showToast("已恢复图片");
    },
  });
}

async function clearQueue() {
  const snap = batchController.getSnapshot();
  if (snap.isBatchRunning) {
    showToast("请先停止正在运行的任务");
    return;
  }
  if (BatchController.shouldConfirmClearBatch(snap.items)) {
    const confirmed = await openAppDialog({
      title: "清空当前队列？",
      message:
        "列表中包含已生成的白底图，清空后队列将被移除（已生成图片仍可在「历史生成」中查看与下载）。",
      confirmLabel: "确认清空",
      confirmVariant: "danger",
    });
    if (!confirmed) return;
  }
  batchController.clearBatch();
  showToast("已清空队列");
}

async function runSingleItem(uid) {
  if (!guardGenerationAllowed()) return;
  const promptText = requireNonEmptyPrompt("生成提示词不能为空");
  if (!promptText) return;
  await batchController.runItem(uid, { prompt: promptText });
}

function showBatchCompletionToast(summary) {
  showToast(
    summary.stoppedForBalance
      ? "余额已触及禁用阈值，已停止剩余任务"
      : `批量完成：成功 ${summary.doneCount}/${summary.totalCount} 张 · 耗时 ${summary.elapsedSec}s · 约 ${BatchController.formatUsd(
          summary.costUsd,
          3
        )}`,
    { duration: 4200 }
  );
}

async function startOrStopBatch() {
  const snap = batchController.getSnapshot();
  if (snap.isBatchRunning) {
    batchController.requestStop();
    showToast("将在当前请求完成后停止队列");
    return;
  }
  if (!guardGenerationAllowed()) return;
  const promptText = requireNonEmptyPrompt("请先输入生成提示词");
  if (!promptText) return;

  let rerunAll = false;
  if (snap.counts.runnableCount === 0 && snap.counts.total > 0) {
    const { settings } = snap;
    const est = snap.estimatedBatchCostUsd;
    const active = getActivePreset();
    const costSegment =
      est !== null ? `预计费用：约 ${BatchController.formatUsd(est, 2)} · ` : "";
    const confirmed = await openAppDialog({
      title: `重新生成全部 ${snap.counts.total} 张？`,
      message: "将按当前提示词与参数重新调用生图接口并产生费用。",
      detail: `${costSegment}场景：${active ? active.name : "自定义"} · ${settings.quality} / ${BatchController.formatExportSizeLabel(
        settings.exportSize
      )}`,
      confirmLabel: "开始重新生成",
    });
    if (!confirmed) return;
    rerunAll = true;
  }

  const summary = await batchController.runBatch({ prompt: promptText, rerunAll });
  if (summary.skipped) return;
  showBatchCompletionToast(summary);
}

async function retryFailedItems() {
  const snap = batchController.getSnapshot();
  if (snap.isBatchRunning || snap.generationDisabled) return;
  const promptText = requireNonEmptyPrompt("请先输入生成提示词");
  if (!promptText) return;
  const summary = await batchController.runBatch({ prompt: promptText, retryFailedOnly: true });
  if (summary.skipped) return;
  showBatchCompletionToast(summary);
}

async function downloadZipByNames(filenames, triggerBtn) {
  if (!filenames.length) return;
  const origLabel = triggerBtn ? triggerBtn.textContent : "";
  if (triggerBtn) {
    triggerBtn.dataset.packing = "true";
    triggerBtn.disabled = true;
    triggerBtn.textContent = "打包中...";
  }
  try {
    await fetchAndSaveZip(filenames);
  } catch (err) {
    showToast(err.message || "下载 ZIP 失败");
  } finally {
    if (triggerBtn) {
      delete triggerBtn.dataset.packing;
      triggerBtn.textContent = origLabel;
      triggerBtn.disabled = false;
    }
  }
}

function handleExportOutcome(result) {
  if (!result || result.skipped) return;
  if (result.mode === "single") {
    showToast(`已开始下载「${result.exportName}」`);
    return;
  }
  if (result.mode === "folder") {
    if (result.cancelled) return;
    if (result.failed === 0) {
      const folderLabel = result.folderName ? `到「${result.folderName}」` : "";
      showToast(`已保存 ${result.saved} 张成品图${folderLabel}`);
    } else if (result.saved > 0) {
      showToast(
        `已保存 ${result.saved}/${result.total} 张，${result.failed} 张失败，可重试或从右侧下拉改用 ZIP`,
        { duration: 5000 }
      );
    } else {
      showToast(
        `保存失败（${result.failed} 张），请检查目录权限或从右侧下拉改用 ZIP`,
        { duration: 5000 }
      );
    }
  }
}

async function downloadAllZip() {
  toggleExportMenu(false);
  try {
    await batchController.exportToZip();
  } catch (err) {
    showToast(err && err.message ? err.message : "下载 ZIP 失败");
  }
}

async function triggerPrimaryExport() {
  toggleExportMenu(false);
  const fallbackMode = batchController.getSnapshot().toolbarState.exportButton.mode;
  try {
    const result = await batchController.exportPrimary();
    handleExportOutcome(result);
  } catch (err) {
    const mode = (err && err.exportMode) || fallbackMode;
    if (mode === "folder") {
      showToast("无法写入所选文件夹，请检查权限或从右侧下拉改用 ZIP", { duration: 4500 });
    } else {
      showToast((err && err.message) || "下载 ZIP 失败");
    }
  }
}

function renderCompareSource(sourceUrl) {
  document.getElementById("sliderStage").classList.toggle("single-mode", !sourceUrl);
  document.getElementById("compareSlider").hidden = !sourceUrl;
  document.getElementById("modalOrigImg").src = sourceUrl || BLANK_IMG;
  updateSlider(sourceUrl ? 50 : 0);
}

function renderComparePrompt({ prompt, edit_instruction } = {}) {
  const viewer = document.getElementById("modalPromptViewer");
  const fullViewer = document.getElementById("modalFullPromptViewer");
  const state = BatchController.computeComparePromptState({ prompt, edit_instruction });
  viewer.open = false;
  viewer.hidden = !state.visible;
  fullViewer.open = false;
  fullViewer.hidden = !state.showFullPromptDisclosure;
  document.getElementById("modalEditInstruction").hidden = !state.showEditInstruction;
  document.getElementById("modalEditInstructionText").textContent = state.editInstructionText;
  document.getElementById("modalInitialPrompt").hidden = !state.showInitialPrompt;
  document.getElementById("modalPromptText").textContent = state.showInitialPrompt ? state.promptText : "";
  document.getElementById("modalFullPromptText").textContent = state.showFullPromptDisclosure ? state.promptText : "";
}

function renderCompareReference(reference) {
  const view = activeCompareView;
  view.reference = reference;
  document.getElementById("compareReference").hidden = !view.parent;
  const sourceButton = document.getElementById("compareSourceReference");
  sourceButton.disabled = !view.sourceUrl;
  const parentButton = document.getElementById("compareParentReference");
  for (const [button, selected] of [
    [sourceButton, reference === "source"],
    [parentButton, reference === "parent"],
  ]) {
    button.classList.toggle("active", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
  const comparesParent = reference === "parent";
  document.getElementById("modalOrigImg").alt = comparesParent ? "上一版成品" : "原图";
  renderCompareSource(comparesParent ? view.parent?.url : view.sourceUrl);
}

function updateRefinementSubmit() {
  const { refining } = batchController.getRefinementState(activeCompareView.rootId);
  document.getElementById("submitRefinement").disabled =
    refining || batchController.isGenerationDisabled();
}

function readRefinementValues() {
  return {
    edit_instruction: document.getElementById("refinementInstruction").value,
    model: document.getElementById("refinementModel").value,
    quality: document.getElementById("refinementQuality").value,
  };
}

function setRefinementParametersExpanded(expanded) {
  document.getElementById("refinementParametersToggle").setAttribute("aria-expanded", String(expanded));
  document.getElementById("refinementParameters").inert = !expanded;
}

function renderRefinementStatus() {
  const values = readRefinementValues();
  const { refining, refineError, retrying, parametersModified } = batchController.getRefinementForm(
    activeCompareView.productImage, values
  );
  const instruction = document.getElementById("refinementInstruction");
  const lengthWarning = document.getElementById("editInstructionLengthWarning");
  lengthWarning.textContent = BatchController.formatEditInstructionLengthWarning(
    values.edit_instruction, instruction.maxLength
  );
  lengthWarning.hidden = !lengthWarning.textContent;
  document.getElementById("refinementParametersModified").hidden = !parametersModified;
  instruction.readOnly = refining;
  document.getElementById("refinementModel").disabled = refining;
  document.getElementById("refinementQuality").disabled = refining;
  updateRefinementSubmit();
  document.getElementById("submitRefinement").textContent = retrying ? "重试微调" : "开始微调";
  const status = document.getElementById("refinementStatus");
  status.textContent = refining ? "正在后台微调…" : refineError;
  status.hidden = !status.textContent;
  status.classList.toggle("error-msg", Boolean(refineError));
}

function renderCompareRevisions() {
  const { productImage, revisions, onSelectRevision, parent } = activeCompareView;
  const row = document.getElementById("compareRevisions");
  const strip = document.getElementById("compareRevisionStrip");
  const focusedId = strip.contains(document.activeElement) ? document.activeElement.dataset.revisionId : null;
  row.hidden = !revisions.length;
  strip.replaceChildren(...revisions.map((revision, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "seg-btn";
    button.dataset.revisionId = revision.id;
    button.textContent = `v${index + 1}`;
    const selected = revision.id === productImage.id;
    button.setAttribute("aria-pressed", String(selected));
    button.classList.toggle("active", selected);
    button.disabled = !onSelectRevision;
    button.addEventListener("click", () => {
      onSelectRevision(revision.id);
      focusCompareRevision(strip, revision.id);
    });
    return button;
  }));
  document.getElementById("compareRevisionOrigin").textContent =
    parent ? `基于 v${revisions.indexOf(parent) + 1} 微调` : "";
  if (focusedId) focusCompareRevision(strip, focusedId);
}

function focusCompareRevision(strip, revisionId) {
  const button = strip.querySelector(`[data-revision-id="${CSS.escape(revisionId)}"]`);
  (button ?? strip.querySelector("[aria-pressed='true']"))?.focus({ preventScroll: true });
}

function renderCompareRefinement() {
  const { productImage, onSelectRevision } = activeCompareView;
  const form = document.getElementById("compareRefinementForm");
  form.hidden = !onSelectRevision;
  if (form.hidden) return;
  const model = document.getElementById("refinementModel");
  const models = batchController.getSnapshot().modelCatalog;
  const { edit_instruction, model: selectedModel, quality } = batchController.getRefinementForm(productImage);
  renderModelOptions(model, models, selectedModel);
  if (selectedModel && !models.some((entry) => entry.id === selectedModel)) {
    model.append(new Option(selectedModel, selectedModel));
  }
  model.prepend(new Option("沿用模型", ""));
  model.value = selectedModel;
  document.getElementById("refinementQuality").value = quality;
  document.getElementById("refinementInstruction").value = edit_instruction;
  document.getElementById("refinementSourceNotice").hidden = Boolean(productImage.source_url);
  renderRefinementStatus();
}

function renderCompareModal({
  name, index, count, productImage, sourceUrl, revisions = [], onSelectRevision,
  batchItemUid, historyRootId,
}) {
  setRefinementParametersExpanded(false);
  const parent = revisions.find((entry) => entry.id === productImage.parent_id);
  activeCompareView = {
    productImage, sourceUrl, revisions, onSelectRevision, parent, batchItemUid, historyRootId,
    rootId: BatchController.revisionRootId(productImage),
  };
  document.getElementById("modalTitle").textContent = `${name}（${index + 1}/${count}）`;
  document.getElementById("modalResultImg").src = productImage.url;
  document.getElementById("modalMetaText").textContent = BatchController.formatResultSummary(
    productImage
  );
  renderCompareReference(!sourceUrl && parent ? "parent" : "source");
  renderComparePrompt(productImage);
  renderCompareRevisions();
  renderCompareRefinement();

  const dl = document.getElementById("modalDownloadLink");
  dl.href = productImage.url;
  dl.download = BatchController.deriveExportFilename(productImage);
  document.getElementById("modalRevisionZipBtn").hidden =
    !historyRootId || !productImage.filename;
  updateCompareNavigation(index, count);
}

function updateCompareNavigation(index, count) {
  const prevBtn = document.getElementById("modalPrevBtn");
  const nextBtn = document.getElementById("modalNextBtn");
  prevBtn.hidden = count <= 1;
  nextBtn.hidden = count <= 1;
  prevBtn.disabled = index <= 0;
  nextBtn.disabled = index < 0 || index >= count - 1;
}

function renderCompareModalForBatch(item, revisionId = item.activeRevisionId) {
  const completed = batchController.getCompletedItems();
  const productImage = item.revisions.find((revision) => revision.id === revisionId) ?? item.result;
  renderCompareModal({
    batchItemUid: item.uid,
    name: item.name,
    index: completed.findIndex((entry) => entry.uid === item.uid),
    count: completed.length,
    productImage,
    sourceUrl: BatchController.hasReadySourcePreview(item) ? item.previewUrl : productImage.source_url,
    revisions: productImage.id ? item.revisions : [],
    onSelectRevision: productImage.id
      ? (nextId) => {
        if (nextId !== item.activeRevisionId) batchController.selectRevision(item.uid, nextId);
        else if (nextId !== productImage.id) renderCompareModalForBatch(item);
      }
      : undefined,
  });
}

function copyPromptWithSelection(promptElement) {
  const selection = window.getSelection();
  if (!selection) return false;
  const range = document.createRange();
  range.selectNodeContents(promptElement);
  selection.removeAllRanges();
  selection.addRange(range);
  try {
    return document.execCommand("copy");
  } finally {
    selection.removeAllRanges();
  }
}

async function copyComparePrompt(elementId = "modalPromptText", label = "提示词") {
  const promptElement = document.getElementById(elementId);
  if (!promptElement || !promptElement.textContent) return;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(promptElement.textContent);
    } else if (!copyPromptWithSelection(promptElement)) {
      throw new Error("Copy unavailable");
    }
    showToast(`已复制${label}`);
  } catch {
    showToast(`无法自动复制，请选择${label}文字手动复制`);
  }
}

function handleCompareModalKeyDown(event) {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) return true;
  if (document.activeElement.matches("input, select, textarea")) return false;
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return false;
  event.preventDefault();
  stepCompareModal(event.key === "ArrowLeft" ? -1 : 1);
  return true;
}

function openCompareModal(uid, trigger) {
  const item = batchController.findItem(uid);
  if (item?.status !== "done" || !item.result) return;
  const parentId = batchController.getRetryParentId(item.revisions, item.activeRevisionId);
  renderCompareModalForBatch(item, parentId);
  if (!document.getElementById("compareModal").classList.contains("open")) showCompareModal(trigger);
}

function openHistoryPreviewModal(index, trigger) {
  const item = historyItems[index];
  if (!item) return;
  const parentId = batchController.getRetryParentId(item.revisions ?? [item], item.id);
  renderCompareModalForHistory(item, parentId);
  showCompareModal(trigger);
}

function renderCompareModalForHistory(item, revisionId) {
  const rootId = BatchController.revisionRootId(item);
  const revisions = item.revisions ?? [item];
  const productImage = revisions.find((entry) => entry.id === revisionId) ?? item;
  renderCompareModal({
    historyRootId: rootId,
    name: item.orig_name,
    index: historyItems.findIndex((entry) => BatchController.revisionRootId(entry) === rootId),
    count: historyItems.length,
    productImage,
    sourceUrl: productImage.source_url,
    revisions,
    onSelectRevision: (nextId) => renderCompareModalForHistory(findHistoryLineage(rootId) ?? item, nextId),
  });
}

function findHistoryLineage(rootId) {
  return historyItems.find((entry) => BatchController.revisionRootId(entry) === rootId);
}

function findHistoryCompareEntry(rootId, compareEntry) {
  return document.querySelector(
    `#historyGrid [data-root-id="${CSS.escape(rootId)}"] [data-compare-entry="${compareEntry}"]`
  );
}

function showCompareModal(trigger) {
  const returnFocus = trigger ?? document.activeElement;
  const compareEntry = returnFocus.dataset.compareEntry;
  const returnCard = returnFocus.closest(".item-card");
  toggleBalancePopover(false);
  const modal = document.getElementById("compareModal");
  const isAlreadyOpen = modal.classList.contains("open");
  modal.classList.add("open");
  overlayStack.open({
    id: "compare-modal",
    container: modal,
    ...(isAlreadyOpen ? {} : {
      returnFocus: () => {
        if (returnFocus.isConnected || !compareEntry) return returnFocus;
        if (returnCard?.dataset.rootId) {
          return findHistoryCompareEntry(returnCard.dataset.rootId, compareEntry) ??
            document.getElementById("tabHistory");
        }
        return returnCard?.querySelector(`[data-compare-entry="${compareEntry}"]`);
      },
    }),
    initialFocus: () => document.getElementById(
      compareEntry === "refine" ? "refinementInstruction" : "closeModalBtn"
    ),
    onDismiss: () => closeModal(),
    onKeyDown: handleCompareModalKeyDown,
  });
}

function stepCompareModal(delta) {
  if (activeCompareView?.historyRootId) {
    const index = historyItems.findIndex((item) => BatchController.revisionRootId(item) === activeCompareView.historyRootId);
    const next = index + delta;
    if (index >= 0 && next >= 0 && next < historyItems.length) openHistoryPreviewModal(next);
    return;
  }
  const list = batchController.getCompletedItems();
  const idx = list.findIndex((entry) => entry.uid === activeCompareView?.batchItemUid);
  const nextIdx = idx + delta;
  if (nextIdx >= 0 && nextIdx < list.length) openCompareModal(list[nextIdx].uid);
}

function updateSlider(val) {
  const pct = Math.max(0, Math.min(100, Number(val)));
  document.getElementById("compareSlider").value = pct;
  document.getElementById("sliderAfterWrap").style.clipPath = `inset(0 0 0 ${pct}%)`;
  document.getElementById("sliderDivider").style.left = `${pct}%`;
  document.getElementById("sliderHandle").style.left = `${pct}%`;
}

function closeModal() {
  const modal = document.getElementById("compareModal");
  if (!modal.classList.contains("open")) return;
  modal.classList.remove("open");
  setRefinementParametersExpanded(false);
  activeCompareView = null;
  renderComparePrompt();
  overlayStack.close("compare-modal");
}

function switchTab(tab) {
  const nextTab = batchController.setActiveTab(tab);
  const isBatch = nextTab === "batch";
  const tabBatch = document.getElementById("tabBatch");
  const tabHistory = document.getElementById("tabHistory");
  tabBatch.classList.toggle("active", isBatch);
  tabHistory.classList.toggle("active", !isBatch);
  tabBatch.setAttribute("aria-selected", isBatch ? "true" : "false");
  tabHistory.setAttribute("aria-selected", !isBatch ? "true" : "false");
  document.getElementById("batchView").style.display = isBatch ? "flex" : "none";
  document.getElementById("historyView").style.display = !isBatch ? "flex" : "none";
  toggleBalancePopover(false);
  if (!isBatch) loadHistory();
}

async function loadHistory({ background = false } = {}) {
  const loadId = ++historyLoadId;
  const grid = document.getElementById("historyGrid");
  if (!background && !historyItems.length) {
    grid.innerHTML = `<div class="panel empty-history">加载历史记录中...</div>`;
  }
  try {
    const response = await fetch("/api/history?limit=40");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (loadId !== historyLoadId) return;
    historyItems = data.items || [];
    batchController.syncHistoryLineages(historyItems);
    renderHistoryGrid();
    refreshHistoryCompare();
  } catch {
    if (loadId !== historyLoadId || background || historyItems.length) return;
    grid.innerHTML = `
      <div class="panel empty-history">
        <span>加载历史记录失败，请检查服务连接后重试。</span>
        <button type="button" class="btn btn-sm" onclick="loadHistory()">重新加载</button>
      </div>
    `;
  }
}

function updateHistoryRevision(rootId, revision) {
  const updated = BatchController.mergeHistoryRevision(historyItems, revision);
  if (updated === historyItems) return;
  historyItems = updated;
  renderHistoryGrid();
  if (activeCompareView?.historyRootId === rootId) {
    renderCompareModalForHistory(findHistoryLineage(rootId), revision.id);
  } else {
    refreshHistoryCompare();
  }
}

function refreshHistoryCompare() {
  if (!activeCompareView?.historyRootId) return;
  const group = findHistoryLineage(activeCompareView.historyRootId);
  updateCompareNavigation(historyItems.indexOf(group), historyItems.length);
  if (group) refreshCompareRevisions(group.revisions ?? [group]);
}

function refreshCompareRevisions(revisions) {
  const previous = activeCompareView.revisions;
  activeCompareView.revisions = revisions;
  activeCompareView.parent = revisions.find((entry) => entry.id === activeCompareView.productImage.parent_id);
  if (previous.length !== revisions.length || revisions.some((entry, index) => entry.id !== previous[index].id)) {
    renderCompareRevisions();
    renderCompareReference(activeCompareView.reference);
  }
}

function renderHistoryGrid() {
  const grid = document.getElementById("historyGrid");
  document.getElementById("historyCountPill").textContent = `当前展示 ${historyItems.length} 组（最多 40 组）`;
  if (!historyItems.length) {
    grid.innerHTML = `<div class="panel empty-history">暂无历史生成记录</div>`;
    return;
  }
  const focused = document.activeElement;
  const focusedRootId = focused.closest("#historyGrid .history-card")?.dataset.rootId;
  const compareEntry = focused.dataset.compareEntry;
  grid.replaceChildren(...historyItems.map((item, index) => {
    const card = document.createElement("article");
    card.className = "item-card history-card";
    card.dataset.rootId = BatchController.revisionRootId(item);
    card.innerHTML = `
        <div class="item-header">
          <span class="item-title" title="${escapeHtml(item.orig_name)}">${escapeHtml(
        item.orig_name
      )}</span>
          ${item.revision_count > 1 ? `<span class="badge badge-running">${Number(item.revision_count)} 版</span>` : ""}
          <span class="badge badge-done">${escapeHtml(item.output_size)}</span>
        </div>
        <div class="img-pane result-pane">
          <button type="button" class="img-pane-trigger" data-compare-entry="image" aria-label="检视 ${escapeHtml(
            item.orig_name
          )}" onclick="openHistoryPreviewModal(${index}, this)">
            <img src="${escapeHtml(item.url)}" alt="${escapeHtml(item.orig_name)} 白底成品" />
            <span class="safe-frame-guide" aria-hidden="true"></span>
          </button>
        </div>
        <div class="item-meta">
          <div>${escapeHtml(BatchController.formatResultSummary(item))}</div>
        </div>
        <div class="item-footer">
          <span class="tabular history-card-time">${new Date(
            item.created_at * 1000
          ).toLocaleString()}</span>
          <div class="item-footer-group">
            <button class="btn btn-sm history-preview-btn" type="button" data-compare-entry="compare" onclick="openHistoryPreviewModal(${index}, this)">${
              item.source_url ? "对比" : "质检大图"
            }</button>
            <button class="btn btn-sm history-preview-btn" type="button" data-compare-entry="refine" onclick="openHistoryPreviewModal(${index}, this)">微调</button>
            <a class="btn btn-sm btn-primary" href="${escapeHtml(item.url)}" download="${escapeHtml(
        BatchController.deriveExportFilename(item)
      )}">下载</a>
          </div>
        </div>
      `;
    return card;
  }));
  if (focusedRootId && compareEntry) {
    const entry = findHistoryCompareEntry(focusedRootId, compareEntry) ?? document.getElementById("tabHistory");
    entry.focus({ preventScroll: true });
  }
}

function downloadHistoryZip() {
  downloadZipByNames(
    historyItems.map((item) => item.filename),
    document.getElementById("historyZipBtn")
  );
}

function toggleExportMenu(forceState) {
  const menu = document.getElementById("exportMenu");
  const btn = document.getElementById("exportMenuBtn");
  if (!menu || !btn) return;
  if (btn.hidden || btn.disabled) {
    menu.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    return;
  }
  const shouldOpen = typeof forceState === "boolean" ? forceState : menu.hidden;
  menu.hidden = !shouldOpen;
  btn.setAttribute("aria-expanded", shouldOpen ? "true" : "false");
}

function bindStudioEvents() {
  const compareForm = document.getElementById("compareRefinementForm");
  const compareBody = document.querySelector("#compareModal .modal-body");
  const compareSidebar = compareBody.querySelector(".compare-sidebar");
  const wideCompare = window.matchMedia("(min-width: 900px)");
  function placeCompareRefinement() {
    const focused = compareForm.contains(document.activeElement) ? document.activeElement : null;
    if (wideCompare.matches) compareSidebar.prepend(compareForm);
    else compareBody.after(compareForm);
    focused?.focus({ preventScroll: true });
  }
  placeCompareRefinement();
  wideCompare.addEventListener("change", placeCompareRefinement);

  const sliderStageEl = document.getElementById("sliderStage");
  const compareSourceImage = document.getElementById("modalOrigImg");
  compareSourceImage.addEventListener("error", () => {
    if (compareSourceImage.src !== BLANK_IMG) renderCompareSource(null);
  });
  document.getElementById("compareSourceReference").addEventListener("click", () => {
    renderCompareReference("source");
  });
  document.getElementById("compareParentReference").addEventListener("click", () => {
    renderCompareReference("parent");
  });
  document.getElementById("modalRevisionZipBtn").addEventListener("click", (event) => {
    const filename = activeCompareView?.productImage.filename;
    if (filename) void downloadZipByNames([filename], event.currentTarget);
  });
  const instruction = document.getElementById("refinementInstruction");
  const submitRefinement = document.getElementById("submitRefinement");
  document.getElementById("refinementParametersToggle").addEventListener("click", (event) => {
    setRefinementParametersExpanded(event.currentTarget.getAttribute("aria-expanded") !== "true");
  });
  instruction.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!submitRefinement.disabled) compareForm.requestSubmit(submitRefinement);
  });
  compareForm.addEventListener("input", renderRefinementStatus);
  compareForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!instruction.value.trim()) {
      instruction.value = "";
      renderRefinementStatus();
      instruction.reportValidity();
      return;
    }
    void batchController.runRefinement(activeCompareView.productImage, {
      ...readRefinementValues(),
      historyRevisions: activeCompareView.historyRootId ? activeCompareView.revisions : undefined,
    });
  });
  let isDraggingSlider = false;

  function updateSliderFromPointer(clientX) {
    const rect = sliderStageEl.getBoundingClientRect();
    if (!rect.width) return;
    updateSlider(((clientX - rect.left) / rect.width) * 100);
  }

  sliderStageEl.addEventListener("pointerdown", (event) => {
    if (sliderStageEl.classList.contains("single-mode")) return;
    isDraggingSlider = true;
    sliderStageEl.setPointerCapture(event.pointerId);
    updateSliderFromPointer(event.clientX);
  });
  sliderStageEl.addEventListener("pointermove", (event) => {
    if (isDraggingSlider) updateSliderFromPointer(event.clientX);
  });
  sliderStageEl.addEventListener("pointerup", (event) => {
    if (!isDraggingSlider) return;
    isDraggingSlider = false;
    sliderStageEl.releasePointerCapture(event.pointerId);
  });
  sliderStageEl.addEventListener("pointercancel", () => {
    isDraggingSlider = false;
  });

  const dropzoneEl = document.getElementById("dropzone");
  const fileInputEl = document.getElementById("fileInput");
  dropzoneEl.addEventListener("click", () => fileInputEl.click());
  fileInputEl.addEventListener("change", (event) => {
    if (event.target.files.length) addFiles(event.target.files);
    event.target.value = "";
  });
  dropzoneEl.addEventListener("dragover", (event) => {
    event.preventDefault();
    dropzoneEl.classList.add("dragover");
  });
  dropzoneEl.addEventListener("dragleave", () => dropzoneEl.classList.remove("dragover"));
  dropzoneEl.addEventListener("drop", (event) => {
    event.preventDefault();
    dropzoneEl.classList.remove("dragover");
    if (event.dataTransfer.files.length) addFiles(event.dataTransfer.files);
  });

  window.addEventListener("paste", (event) => {
    const items = event.clipboardData && event.clipboardData.items;
    if (!items) return;
    const files = [];
    for (const entry of items) {
      if (entry.kind === "file") {
        const blob = entry.getAsFile();
        if (blob && BatchController.isSupportedSourceImageFile(blob)) files.push(blob);
      }
    }
    if (files.length) addFiles(files);
  });

  document.getElementById("promptInput").addEventListener("input", syncPromptEditorState);
  for (const field of ADVANCED_FIELD_CONTROLS) {
    document.getElementById(field.id).addEventListener("change", (event) => {
      batchController.updateSettings({ [field.key]: event.target.value });
    });
  }

  document.addEventListener("click", (event) => {
    const pop = document.getElementById("balancePopover");
    const btn = document.getElementById("balanceStatus");
    if (!pop.hidden && !pop.contains(event.target) && !btn.contains(event.target)) {
      toggleBalancePopover(false);
    }
    const splitWrap = document.getElementById("exportSplitWrap");
    const exportMenu = document.getElementById("exportMenu");
    if (exportMenu && !exportMenu.hidden && splitWrap && !splitWrap.contains(event.target)) {
      toggleExportMenu(false);
    }
  });

  window.addEventListener("keydown", (event) => {
    if (overlayStack.handleKeyDown(event)) {
      return;
    }
    if (event.key === "Escape") {
      toggleBalancePopover(false);
      toggleExportMenu(false);
    } else if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      const snap = batchController.getSnapshot();
      if (snap.activeTab === "batch" && snap.counts.total > 0 && !snap.isBatchRunning) {
        event.preventDefault();
        startOrStopBatch();
      }
    }
  });

  const headerEl = document.getElementById("studioHeader");
  if (headerEl && typeof ResizeObserver === "function") {
    headerResizeObserver = new ResizeObserver(() => syncHeaderHeight());
    headerResizeObserver.observe(headerEl);
  }
  window.addEventListener("resize", () => {
    syncHeaderHeight();
    overlayStack.syncScrollLock();
    renderToolbarAndDock(batchController.getSnapshot());
  });
}

window.ProductStudioApp = {
  boot() {
    bindStudioEvents();
    loadInspectPreferences();
    setPromptEditorOpen(false);
    renderToolbarAndDock(batchController.getSnapshot());
    syncHeaderHeight();
    initApp();
  },
};
