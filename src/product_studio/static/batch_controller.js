(function (root, factory) {
  const exportsObj = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = exportsObj;
  }
  if (root) {
    root.ProductStudioBatchController = exportsObj;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const QUALITY_OPTION_DESCRIPTIONS = {
    low: "快速省钱",
    medium: "主力推荐",
    high: "最高细节",
  };

  const INTERNAL_ID_PREFIX_RE = /^[0-9a-f]{12}_(.+)$/i;
  const HEIF_EXT_RE = /\.(heic|heif)$/i;
  const HEIF_MIME_TYPES = new Set(["image/heic", "image/heif"]);
  const VALID_QUALITIES = new Set(["low", "medium", "high"]);
  const VALID_EXPORT_SIZES = new Set(["1000x1000", "800x800", "native"]);
  const VALID_EXPORT_FORMATS = new Set(["png", "jpg", "webp"]);
  const DEFAULT_PREVIEW_CONCURRENCY = 4;
  const DEFAULT_FACTORY_SETTINGS = Object.freeze({
    model: "gpt-image-2.5-sunburst",
    quality: "medium",
    concurrency: 2,
    exportSize: "1000x1000",
    exportFormat: "png",
  });
  const SETTINGS_FIELDS = [
    { key: "model", apiKey: "model", type: "string" },
    { key: "quality", apiKey: "quality", type: "string" },
    { key: "concurrency", apiKey: "concurrency", type: "int" },
    { key: "exportSize", apiKey: "export_size", type: "string" },
    { key: "exportFormat", apiKey: "export_format", type: "string" },
  ];

  function resolvePrimaryExportMode(doneCount, supportsFolderExport = false) {
    if (doneCount === 1) return "single";
    return supportsFolderExport ? "folder" : "zip";
  }

  function formatPrimaryExportLabel(exportMode, doneCount) {
    if (exportMode === "single") return "下载图片 (1 张)";
    const baseLabel = exportMode === "folder" ? "保存到文件夹" : "打包下载 ZIP";
    return doneCount >= 2 ? `${baseLabel} (${doneCount} 张)` : baseLabel;
  }

  function computeToolbarState({
    total,
    doneCount,
    pendingCount,
    runningCount = 0,
    errorCount,
    isBatchRunning,
    stopRequested,
    generationDisabled,
    apiConfigured,
    supportsFolderExport = false,
    isExporting = false,
  }) {
    const runnable = pendingCount + errorCount;
    const retryFailedVisible = errorCount > 0 && !isBatchRunning;
    const exportMode = resolvePrimaryExportMode(doneCount, supportsFolderExport);
    const exportLabel = formatPrimaryExportLabel(exportMode, doneCount);
    const exportDisabled = doneCount === 0 || isExporting;
    const exportSplitVisible = Boolean(supportsFolderExport && doneCount >= 2);
    const exportSplitDisabled = !exportSplitVisible || isExporting;

    function buildExportState(variant) {
      return {
        exportButton: {
          variant,
          disabled: exportDisabled,
          mode: exportMode,
          label: exportLabel,
        },
        exportSplitVisible,
        exportSplitDisabled,
      };
    }

    if (isBatchRunning) {
      return {
        runButton: {
          variant: "danger",
          disabled: false,
          label: stopRequested
            ? "正在停止..."
            : `停止剩余任务 (${doneCount}/${total})`,
        },
        ...buildExportState("secondary"),
        retryFailedVisible,
      };
    }

    if (generationDisabled) {
      return {
        runButton: {
          variant: "secondary",
          disabled: true,
          label: !apiConfigured ? "未检测到 API_KEY" : "余额不足，已禁用生图",
        },
        ...buildExportState(doneCount > 0 ? "primary" : "secondary"),
        retryFailedVisible,
      };
    }

    if (runningCount > 0 && runnable === 0) {
      return {
        runButton: {
          variant: "secondary",
          disabled: true,
          label: `生成中... (${runningCount} 张)`,
        },
        ...buildExportState("secondary"),
        retryFailedVisible,
      };
    }

    const allDone =
      total > 0 && runnable === 0 && runningCount === 0 && doneCount > 0;
    if (allDone) {
      return {
        runButton: {
          variant: "secondary",
          disabled: false,
          label: `重新生成全部 (${total} 张)`,
        },
        ...buildExportState("primary"),
        retryFailedVisible,
      };
    }

    return {
      runButton: {
        variant: "primary",
        disabled: total === 0,
        label:
          runnable > 0
            ? `开始批量生成 (${runnable} 张待处理)`
            : "请先上传图片",
      },
      ...buildExportState("secondary"),
      retryFailedVisible,
    };
  }

  function isPromptModified(currentText, presetPrompt) {
    const normalizedCurrent = String(currentText || "").trim();
    const normalizedPreset = String(presetPrompt || "").trim();
    return normalizedCurrent !== normalizedPreset;
  }

  function computePromptDisclosureState({
    isOpen = false,
    currentText = "",
    presetPrompt = "",
    presetName = "",
  } = {}) {
    const isModified = isPromptModified(currentText, presetPrompt);
    const trimmedName = String(presetName || "").trim();
    return {
      isModified,
      summaryPresetName: trimmedName || "自定义提示词",
      toggleActionLabel: isOpen ? "收起" : "展开",
    };
  }

  function formatEditInstructionLengthWarning(editInstruction, maxLength) {
    const length = editInstruction.length;
    return length >= maxLength - 200 ? `${length} / ${maxLength}` : "";
  }

  function computeComparePromptState({ prompt, edit_instruction } = {}) {
    const promptText = typeof prompt === "string" ? prompt : "";
    const editInstructionText =
      typeof edit_instruction === "string" ? edit_instruction : "";
    const hasPrompt = promptText.length > 0;
    const hasEditInstruction = editInstructionText.length > 0;
    return {
      visible: hasPrompt || hasEditInstruction,
      showEditInstruction: hasEditInstruction,
      editInstructionText,
      showInitialPrompt: !hasEditInstruction && hasPrompt,
      showFullPromptDisclosure: hasEditInstruction && hasPrompt,
      promptText: hasPrompt ? promptText : "",
    };
  }

  function computeMobileDockState({ activeTab = "batch", batchCount = 0 } = {}) {
    return {
      visible: activeTab === "batch" && Number(batchCount) > 0,
    };
  }

  function formatUsd(amount, digits = 2) {
    const num = Number(amount);
    if (!Number.isFinite(num)) return `$${(0).toFixed(digits)}`;
    return `$${num.toFixed(digits)}`;
  }

  function formatCompactBalanceLabel(balance) {
    if (!balance || !balance.configured) {
      return "未配置";
    }
    return formatUsd(balance.remaining_usd, 2);
  }

  function hasCustomAdvancedSettings(current, defaults) {
    if (!current || !defaults) return false;
    const keys = Object.keys(defaults);
    for (const key of keys) {
      if (String(current[key]) !== String(defaults[key])) {
        return true;
      }
    }
    return false;
  }

  function computeAdvancedDrawerState(
    current,
    globalDefaults,
    factoryDefaults,
    { isSaving = false, isConfigLoaded = true } = {}
  ) {
    const hasUnsavedChanges = hasCustomAdvancedSettings(current, globalDefaults);
    const differsFromFactory = hasCustomAdvancedSettings(current, factoryDefaults);
    return {
      hasUnsavedChanges: isConfigLoaded && hasUnsavedChanges,
      canSaveGlobalDefaults: isConfigLoaded && hasUnsavedChanges && !isSaving,
      canRevertToGlobal: isConfigLoaded && hasUnsavedChanges,
      canResetToFactory: isConfigLoaded && differsFromFactory,
    };
  }

  function shouldConfirmClearBatch(items) {
    if (!Array.isArray(items)) return false;
    return items.some((item) => item && item.status === "done");
  }

  function formatResultSummary(result) {
    if (!result) return "";
    const parts = [];
    if (result.output_size) parts.push(String(result.output_size));
    if (result.size_kb !== undefined && result.size_kb !== null) {
      parts.push(`${result.size_kb} KB`);
    }
    if (result.elapsed !== undefined && result.elapsed !== null) {
      parts.push(`耗时 ${result.elapsed}s`);
    }
    if (result.cost_usd !== undefined && result.cost_usd !== null) {
      const cost = Number(result.cost_usd);
      if (Number.isFinite(cost)) {
        parts.push(`约 $${cost.toFixed(3)}`);
      }
    }
    return parts.join(" · ");
  }

  function resolveModelUnitEstimates(model, modelCatalog) {
    if (!model || !Array.isArray(modelCatalog)) return null;
    const entry = modelCatalog.find((item) => item && item.id === model);
    return entry &&
      entry.unit_estimates_usd &&
      typeof entry.unit_estimates_usd === "object"
      ? entry.unit_estimates_usd
      : null;
  }

  function estimateUnitCostUsd(model, quality, modelCatalog) {
    const modelTable = resolveModelUnitEstimates(model, modelCatalog);
    if (!modelTable) return null;
    const rawEstimate =
      modelTable[quality] !== undefined ? modelTable[quality] : modelTable.medium;
    const numericEstimate = Number(rawEstimate);
    if (!Number.isFinite(numericEstimate) || numericEstimate <= 0) return null;
    return numericEstimate;
  }

  function estimateBatchCostUsd(count, model, quality, modelCatalog) {
    const unitUsd = estimateUnitCostUsd(model, quality, modelCatalog);
    if (unitUsd === null) return null;
    const safeCount = Math.max(0, Number(count) || 0);
    return Number((safeCount * unitUsd).toFixed(3));
  }

  function formatQualityOptionLabel(model, quality, modelCatalog) {
    const normalizedQuality = QUALITY_OPTION_DESCRIPTIONS[quality] ? quality : "medium";
    const description = QUALITY_OPTION_DESCRIPTIONS[normalizedQuality];
    const unitUsd = estimateUnitCostUsd(model, normalizedQuality, modelCatalog);
    if (unitUsd === null) {
      return `${normalizedQuality}（${description}）`;
    }
    const priceText = `$${Number(unitUsd.toFixed(3))}`;
    return `${normalizedQuality}（${description} · 约 ${priceText}/张）`;
  }

  function formatExportSizeLabel(exportSize) {
    return exportSize === "native" ? "原图比例" : String(exportSize || "");
  }

  function parseRetryAfterSeconds(rawHeader) {
    if (rawHeader == null) return null;
    const text = String(rawHeader).trim();
    if (!text) return null;
    const numeric = Number(text);
    if (Number.isFinite(numeric) && numeric >= 0) {
      return numeric === 0 ? 0 : Math.ceil(numeric);
    }
    return null;
  }

  function formatRateLimitError(msg, errorCode, retryAfterSeconds) {
    const lower = msg.toLowerCase();
    if (
      errorCode === "INSUFFICIENT_QUOTA" ||
      lower.includes("insufficient_quota") ||
      lower.includes("exceeded your current quota")
    ) {
      return "上游账户额度不足（429）：请检查 API Key 余额或账单上限。";
    }
    if (errorCode === "UPSTREAM_QUEUE_TIMEOUT") {
      if (msg) return msg;
      return retryAfterSeconds !== null && retryAfterSeconds > 0
        ? `上游排队等待超时（429）：请约 ${retryAfterSeconds} 秒后重试失败项。`
        : "上游排队等待超时（429）：请稍后重试失败项。";
    }
    if (retryAfterSeconds === 0) {
      return "上游限流（429）：当前可立即重试失败项，或降低并发数。";
    }
    if (retryAfterSeconds !== null) {
      return `上游限流（429）：请约 ${retryAfterSeconds} 秒后重试失败项，或降低并发数。`;
    }
    return "请求过于频繁（429）：请降低并发数或稍等几秒后重试失败项。";
  }

  function formatFriendlyError(rawMessage, statusCode, options) {
    const msg = String(rawMessage || "").trim();
    const code = Number(statusCode || 0);
    const opts = options && typeof options === "object" ? options : {};
    const errorCode = String(opts.errorCode || "").trim().toUpperCase();
    const retryAfterSeconds = parseRetryAfterSeconds(opts.retryAfterSeconds);
    if (code === 401) {
      return "鉴权失败（401）：请检查访问密钥或重新登录后重试。";
    }
    if (code === 402) {
      return msg || "余额已触及禁用阈值，请调整预算后再试。";
    }
    if (
      code === 429 ||
      errorCode === "INSUFFICIENT_QUOTA" ||
      errorCode === "UPSTREAM_QUEUE_TIMEOUT" ||
      errorCode === "UPSTREAM_RATE_LIMITED"
    ) {
      return formatRateLimitError(msg, errorCode, retryAfterSeconds);
    }
    if (code === 504) {
      return "单张生成超时（504）：服务繁忙，可点击“重试”重新生成。";
    }
    if (code === 502 || code === 503) {
      return "上游服务暂时不可用，请稍后重试。";
    }
    if (!code) {
      if (msg.includes("401")) {
        return "鉴权失败（401）：请检查访问密钥或重新登录后重试。";
      }
      if (msg.includes("402") || msg.includes("余额")) {
        return msg || "余额已触及禁用阈值，请调整预算后再试。";
      }
      if (msg.includes("429")) {
        return formatRateLimitError(msg, errorCode, retryAfterSeconds);
      }
      if (msg.includes("超时")) {
        return "单张生成超时（504）：服务繁忙，可点击“重试”重新生成。";
      }
      if (msg.includes("502") || msg.includes("503")) {
        return "上游服务暂时不可用，请稍后重试。";
      }
    }
    if (!msg) return "生成失败，请点击重试。";
    return msg.length > 160 ? msg.slice(0, 160) + "…" : msg;
  }

  function isStaleBalanceSnapshot(current, incoming) {
    if (!current || !incoming) return false;
    if (!current.configured || !incoming.configured) return false;
    if (
      current.key_fingerprint !== incoming.key_fingerprint ||
      current.billing_month !== incoming.billing_month
    ) {
      return false;
    }
    const curCount = Number(current.request_count || 0);
    const nextCount = Number(incoming.request_count || 0);
    if (nextCount < curCount) return true;
    if (
      nextCount === curCount &&
      Number(incoming.used_usd || 0) < Number(current.used_usd || 0)
    ) {
      return true;
    }
    return false;
  }

  function normalizeFileMeta(fileLike) {
    if (!fileLike || typeof fileLike !== "object") return null;
    return {
      mime: String(fileLike.type || "").trim().toLowerCase(),
      name: String(fileLike.name || "").trim(),
    };
  }

  function needsServerPreview(fileLike) {
    const meta = normalizeFileMeta(fileLike);
    if (!meta) return false;
    return HEIF_MIME_TYPES.has(meta.mime) || HEIF_EXT_RE.test(meta.name);
  }

  function isSupportedSourceImageFile(fileLike) {
    const meta = normalizeFileMeta(fileLike);
    if (!meta) return false;
    return meta.mime.startsWith("image/") || HEIF_EXT_RE.test(meta.name);
  }

  function hasReadySourcePreview(item) {
    return Boolean(item && item.previewStatus === "ready" && item.previewUrl);
  }

  function basenameOf(rawName) {
    const text = String(rawName || "").trim();
    if (!text) return "";
    const parts = text.split(/[\\/]/);
    return parts[parts.length - 1] || "";
  }

  function deriveExportFilename(itemOrFilename) {
    if (itemOrFilename && typeof itemOrFilename === "object") {
      const explicit = basenameOf(itemOrFilename.export_filename);
      if (explicit) return explicit;
      return deriveExportFilename(itemOrFilename.filename);
    }
    const safeName = basenameOf(itemOrFilename);
    if (!safeName) return "product_white.png";
    const matched = INTERNAL_ID_PREFIX_RE.exec(safeName);
    return matched ? matched[1] : safeName;
  }

  function revisionRootId(revision) {
    return revision?.root_id || revision?.id;
  }

  function compareRevisionOrder(left, right) {
    return (left.created_at ?? 0) - (right.created_at ?? 0) ||
      (left.id > right.id ? 1 : left.id < right.id ? -1 : 0);
  }

  function mergeRevisions(existing, incoming) {
    const byId = new Map([...existing, ...incoming].map((revision) => [revision.id, revision]));
    const revisions = [...byId.values()];
    return revisions.every((revision) => Number.isFinite(revision.created_at))
      ? revisions.sort(compareRevisionOrder)
      : revisions;
  }

  function mergeHistoryRevision(history, revision) {
    const rootId = revisionRootId(revision);
    const group = history.find((entry) => revisionRootId(entry) === rootId);
    if (!group) return history;
    const revisions = mergeRevisions(group.revisions ?? [group], [revision]);
    const updated = {
      ...revisions.at(-1),
      orig_name: group.orig_name,
      revision_count: revisions.length,
      revisions,
    };
    return history.map((entry) => entry === group ? updated : entry)
      .sort((left, right) => compareRevisionOrder(right, left));
  }

  function allocateUniqueExportFilename(desiredName, usedLowerNames) {
    const safeName = basenameOf(desiredName) || "product_white.png";
    const lower = safeName.toLowerCase();
    if (!usedLowerNames.has(lower)) {
      usedLowerNames.add(lower);
      return safeName;
    }
    const dotIndex = safeName.lastIndexOf(".");
    const stem = dotIndex > 0 ? safeName.slice(0, dotIndex) : safeName;
    const ext = dotIndex > 0 ? safeName.slice(dotIndex) : "";
    let counter = 2;
    while (true) {
      const candidate = `${stem}_${counter}${ext}`;
      const candidateLower = candidate.toLowerCase();
      if (!usedLowerNames.has(candidateLower)) {
        usedLowerNames.add(candidateLower);
        return candidate;
      }
      counter += 1;
    }
  }

  function planBatchExportNames(items, existingNames = []) {
    const usedLowerNames = new Set();
    for (const existing of existingNames || []) {
      const safe = basenameOf(existing);
      if (safe) usedLowerNames.add(safe.toLowerCase());
    }
    return (items || []).map((item) => {
      const source = item && item.result ? item.result : item;
      const desired = deriveExportFilename(source);
      const exportName = allocateUniqueExportFilename(desired, usedLowerNames);
      return { item, exportName };
    });
  }

  async function readExistingDirectoryNames(dirHandle) {
    const existing = [];
    if (dirHandle && typeof dirHandle.keys === "function") {
      for await (const name of dirHandle.keys()) {
        existing.push(name);
      }
      return existing;
    }
    if (dirHandle && typeof dirHandle.entries === "function") {
      for await (const [name] of dirHandle.entries()) {
        existing.push(name);
      }
    }
    return existing;
  }

  async function exportItemsToDirectory(items, { pickDirectory, fetchBlob, onProgress }) {
    const list = Array.isArray(items) ? items : [];
    if (list.length === 0) {
      return {
        cancelled: false,
        saved: 0,
        failed: 0,
        total: 0,
        folderName: "",
        savedNames: [],
        errors: [],
      };
    }

    let dirHandle;
    try {
      dirHandle = await pickDirectory();
    } catch (err) {
      if (err && err.name === "AbortError") {
        return {
          cancelled: true,
          saved: 0,
          failed: 0,
          total: list.length,
          folderName: "",
          savedNames: [],
          errors: [],
        };
      }
      throw err;
    }

    const existingNames = await readExistingDirectoryNames(dirHandle);
    const planned = planBatchExportNames(list, existingNames);
    const savedNames = [];
    const errors = [];
    let saved = 0;
    let failed = 0;

    for (let index = 0; index < planned.length; index += 1) {
      const { item, exportName } = planned[index];
      if (typeof onProgress === "function") {
        onProgress({ current: index + 1, total: planned.length, exportName });
      }
      let writable = null;
      let fileCreated = false;
      try {
        const blob = await fetchBlob(item);
        const fileHandle = await dirHandle.getFileHandle(exportName, { create: true });
        fileCreated = true;
        writable = await fileHandle.createWritable();
        await writable.write(blob);
        await writable.close();
        writable = null;
        saved += 1;
        savedNames.push(exportName);
      } catch (err) {
        if (writable && typeof writable.abort === "function") {
          try {
            await writable.abort();
          } catch {
            // ignore cleanup errors
          }
        }
        if (fileCreated && typeof dirHandle.removeEntry === "function") {
          try {
            await dirHandle.removeEntry(exportName);
          } catch {
            // ignore cleanup errors
          }
        }
        failed += 1;
        errors.push({
          exportName,
          message: err && err.message ? err.message : "写入失败",
        });
      }
    }

    return {
      cancelled: false,
      saved,
      failed,
      total: planned.length,
      folderName: (dirHandle && dirHandle.name) || "",
      savedNames,
      errors,
    };
  }

  function coerceSettingsFromApi(raw, fallback) {
    const normalized = { ...fallback };
    if (!raw || typeof raw !== "object") return normalized;
    for (const field of SETTINGS_FIELDS) {
      if (!(field.apiKey in raw)) continue;
      const rawValue = raw[field.apiKey];
      if (field.type === "int") {
        const parsed = parseInt(rawValue, 10);
        if (Number.isInteger(parsed)) normalized[field.key] = parsed;
      } else if (rawValue !== undefined && rawValue !== null && String(rawValue).trim()) {
        normalized[field.key] = String(rawValue).trim();
      }
    }
    return normalized;
  }

  function serializeSettingsForApi(settings) {
    const payload = {};
    for (const field of SETTINGS_FIELDS) {
      payload[field.apiKey] =
        field.type === "int" ? Number(settings[field.key]) : String(settings[field.key]);
    }
    return payload;
  }

  function sanitizeSettings(candidate, fallback, modelCatalog) {
    const base = { ...DEFAULT_FACTORY_SETTINGS, ...(fallback || {}) };
    const input = candidate && typeof candidate === "object" ? candidate : {};
    const allowedModels = Array.isArray(modelCatalog)
      ? new Set(modelCatalog.map((entry) => entry && entry.id).filter(Boolean))
      : null;

    let model =
      typeof input.model === "string" && input.model.trim() ? input.model.trim() : base.model;
    if (allowedModels && allowedModels.size > 0 && !allowedModels.has(model)) {
      model = allowedModels.has(base.model)
        ? base.model
        : Array.from(allowedModels)[0];
    }

    const rawQuality = typeof input.quality === "string" ? input.quality.trim() : "";
    const quality = VALID_QUALITIES.has(rawQuality) ? rawQuality : base.quality;

    const parsedConcurrency =
      input.concurrency !== undefined && input.concurrency !== null && input.concurrency !== ""
        ? Number(input.concurrency)
        : NaN;
    const concurrency =
      Number.isInteger(parsedConcurrency) &&
      parsedConcurrency >= 1 &&
      parsedConcurrency <= 4
        ? parsedConcurrency
        : base.concurrency;

    const rawExportSize = typeof input.exportSize === "string" ? input.exportSize.trim() : "";
    const exportSize = VALID_EXPORT_SIZES.has(rawExportSize)
      ? rawExportSize
      : base.exportSize;

    const rawExportFormat =
      typeof input.exportFormat === "string" ? input.exportFormat.trim().toLowerCase() : "";
    const exportFormat = VALID_EXPORT_FORMATS.has(rawExportFormat)
      ? rawExportFormat
      : base.exportFormat;

    return {
      model,
      quality,
      concurrency,
      exportSize,
      exportFormat,
    };
  }

  function createBatchController(options = {}) {
    const adapters = options.adapters && typeof options.adapters === "object" ? options.adapters : {};
    const now = typeof options.now === "function" ? options.now : () => Date.now();
    const previewConcurrency =
      Number.isInteger(options.previewConcurrency) && options.previewConcurrency > 0
        ? options.previewConcurrency
        : DEFAULT_PREVIEW_CONCURRENCY;
    const listeners = new Set();
    const refinements = new Map();

    let factoryDefaults = { ...DEFAULT_FACTORY_SETTINGS };
    let globalDefaults = { ...factoryDefaults };
    let settings = { ...globalDefaults };
    let modelCatalog = [];
    let builtInPresets = [];
    let isConfigLoaded = false;
    let isSavingGlobalDefaults = false;
    let apiConfigured = true;
    let balance = null;
    let activeTab = "batch";
    let items = [];
    let pasteCounter = 0;
    let uidCounter = 0;
    let isBatchRunning = false;
    let stopRequested = false;
    let isExporting = false;
    let exportProgressText = "";
    const pendingPreviewItems = [];
    let activePreviewRequests = 0;

    function createObjectUrl(blobOrFile) {
      if (typeof adapters.createObjectUrl === "function") {
        return adapters.createObjectUrl(blobOrFile);
      }
      if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
        return URL.createObjectURL(blobOrFile);
      }
      return "";
    }

    function revokeObjectUrl(url) {
      if (!url) return;
      if (typeof adapters.revokeObjectUrl === "function") {
        adapters.revokeObjectUrl(url);
        return;
      }
      if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(url);
      }
    }

    function supportsFolderExport() {
      return typeof adapters.supportsFolderExport === "function"
        ? Boolean(adapters.supportsFolderExport())
        : false;
    }

    function isGenerationDisabled() {
      return Boolean(balance && balance.disabled);
    }

    function buildQualityOptionLabels(model) {
      return {
        low: formatQualityOptionLabel(model, "low", modelCatalog),
        medium: formatQualityOptionLabel(model, "medium", modelCatalog),
        high: formatQualityOptionLabel(model, "high", modelCatalog),
      };
    }

    function buildParamSummaryText(currentSettings) {
      const sizeLabel = formatExportSizeLabel(currentSettings.exportSize);
      return `${currentSettings.quality} · ${sizeLabel} ${String(
        currentSettings.exportFormat
      ).toUpperCase()} · ${currentSettings.concurrency}路并发`;
    }

    function getSnapshot() {
      const total = items.length;
      let doneCount = 0;
      let runningCount = 0;
      let errorCount = 0;
      let pendingCount = 0;
      for (const item of items) {
        if (item.status === "done") doneCount += 1;
        else if (item.status === "running") runningCount += 1;
        else if (item.status === "error") errorCount += 1;
        else pendingCount += 1;
      }
      const runnableCount = pendingCount + errorCount;
      const nextChargeCount = runnableCount > 0 ? runnableCount : total;
      const estimatedBatchCostUsd = estimateBatchCostUsd(
        nextChargeCount,
        settings.model,
        settings.quality,
        modelCatalog
      );
      const generationDisabled = isGenerationDisabled();
      const toolbarState = computeToolbarState({
        total,
        doneCount,
        pendingCount,
        runningCount,
        errorCount,
        isBatchRunning,
        stopRequested,
        generationDisabled,
        apiConfigured: !(balance && !balance.configured) && apiConfigured,
        supportsFolderExport: supportsFolderExport(),
        isExporting,
      });
      const advancedDrawerState = computeAdvancedDrawerState(
        settings,
        globalDefaults,
        factoryDefaults,
        { isSaving: isSavingGlobalDefaults, isConfigLoaded }
      );
      const mobileDockState = computeMobileDockState({
        activeTab,
        batchCount: total,
      });

      return {
        items: items.map((entry) => ({ ...entry })),
        counts: {
          total,
          doneCount,
          runningCount,
          errorCount,
          pendingCount,
          runnableCount,
          nextChargeCount,
        },
        isBatchRunning,
        stopRequested,
        isExporting,
        exportProgressText,
        isConfigLoaded,
        isSavingGlobalDefaults,
        apiConfigured,
        generationDisabled,
        activeTab,
        balance: balance ? { ...balance } : null,
        modelCatalog: modelCatalog.slice(),
        builtInPresets: builtInPresets.slice(),
        factoryDefaults: { ...factoryDefaults },
        globalDefaults: { ...globalDefaults },
        settings: { ...settings },
        qualityOptionLabels: buildQualityOptionLabels(settings.model),
        paramSummaryText: buildParamSummaryText(settings),
        estimatedBatchCostUsd,
        toolbarState,
        advancedDrawerState,
        mobileDockState,
      };
    }

    function emit(changeType = "state", detail = null) {
      if (listeners.size === 0) return;
      const snapshot = getSnapshot();
      for (const listener of listeners) {
        listener(snapshot, { type: changeType, detail });
      }
    }

    function subscribe(listener) {
      if (typeof listener !== "function") return () => {};
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    }

    function applyBalanceSnapshot(nextBalance, { authoritative = false } = {}) {
      if (!nextBalance || typeof nextBalance !== "object") return false;
      if (!authoritative && isStaleBalanceSnapshot(balance, nextBalance)) {
        return false;
      }
      balance = { ...nextBalance };
      emit("balance", balance);
      return true;
    }

    async function refreshBalance() {
      if (typeof adapters.refreshBalance !== "function") return null;
      try {
        const data = await adapters.refreshBalance();
        if (data && typeof data === "object") {
          applyBalanceSnapshot(data, { authoritative: true });
        }
        return data || null;
      } catch {
        return null;
      }
    }

    function setActiveTab(tab) {
      activeTab = tab === "history" ? "history" : "batch";
      emit("tab", activeTab);
      return activeTab;
    }

    function findItem(uid) {
      return items.find((entry) => entry.uid === uid) || null;
    }

    function getCompletedItems() {
      return items.filter((entry) => entry.status === "done" && entry.result);
    }

    function selectRevision(uid, revisionId) {
      const item = findItem(uid);
      if (item?.status !== "done") return false;
      const revision = item.revisions.find((entry) => entry.id === revisionId);
      if (!revision) return false;
      if (item.result !== revision) {
        item.result = revision;
        emit("item", { uid, reason: "revision_selected" });
      }
      return true;
    }

    function syncRevision(revision, historyRevisions) {
      const rootId = revisionRootId(revision);
      if (!rootId) return;
      for (const item of getCompletedItems()) {
        if (revisionRootId(item.result) !== rootId) continue;
        const matching = historyRevisions.filter((entry) => revisionRootId(entry) === rootId);
        item.revisions = mergeRevisions(matching, [...item.revisions, revision]);
        selectRevision(item.uid, revision.id);
      }
    }

    function syncHistoryLineages(lineages) {
      const revisionsByRoot = new Map(lineages.map((lineage) => [
        revisionRootId(lineage), lineage.revisions,
      ]));
      for (const item of getCompletedItems()) {
        const revisions = revisionsByRoot.get(revisionRootId(item.result));
        if (!revisions?.length) continue;
        const activeRevisionId = item.activeRevisionId;
        item.revisions = revisions;
        item.result = revisions.find((revision) => revision.id === activeRevisionId) ?? revisions.at(-1);
        const reason = item.activeRevisionId === activeRevisionId ? "revisions_synced" : "revision_selected";
        emit("item", { uid: item.uid, reason });
      }
    }

    function getRefinementState(rootId) {
      return {
        refining: false,
        refineDraft: "",
        refineError: "",
        ...refinements.get(rootId),
      };
    }

    function getRetryParentId(revisions, defaultId) {
      const selected = revisions.find((revision) => revision.id === defaultId);
      const state = refinements.get(revisionRootId(selected));
      const failedParentId = state?.refineOptions?.parentId;
      return state?.refineError && revisions.some((revision) => revision.id === failedParentId)
        ? failedParentId
        : defaultId;
    }

    function getRefinementForm(parent, currentValues) {
      const state = getRefinementState(revisionRootId(parent));
      const retained = state.refineOptions?.parentId === parent.id ? state.refineOptions : null;
      const values = {
        edit_instruction: retained ? state.refineDraft : "",
        model: retained?.model ?? parent.model ?? "",
        quality: retained?.quality ?? parent.quality ?? "",
      };
      const refineError = retained ? state.refineError : "";
      const retrying = Boolean(refineError) && (!currentValues ||
        (currentValues.edit_instruction.trim() === values.edit_instruction.trim() &&
          currentValues.model === values.model && currentValues.quality === values.quality));
      const { model, quality } = currentValues ?? values;
      const parametersModified = Boolean(
        (model && model !== parent.model) || (quality && quality !== parent.quality)
      );
      return { ...values, refining: state.refining, refineError, retrying, parametersModified };
    }

    async function runRefinement(parent, {
      edit_instruction, model, quality, historyRevisions = [],
    } = {}) {
      const rootId = revisionRootId(parent);
      const instruction = String(edit_instruction || "").trim();
      if (!parent?.id || !instruction) return { skipped: true, reason: "unavailable" };
      if (refinements.get(rootId)?.refining) return { skipped: true, reason: "refining" };
      if (isGenerationDisabled()) return { skipped: true, reason: "disabled" };

      const request = {
        parent_id: parent.id,
        edit_instruction: instruction,
        ...(model ? { model } : {}),
        ...(quality ? { quality } : {}),
      };
      const draft = {
        refineDraft: String(edit_instruction),
        refineOptions: { parentId: parent.id, model, quality },
      };
      refinements.set(rootId, { ...draft, refining: true });
      emit("refinement_started", { rootId });
      let revision;
      let refineError;
      try {
        const response = await adapters.refineImage(request);
        const data = response?.data || {};
        if (data.balance) applyBalanceSnapshot(data.balance);
        if (response?.ok && data.id) {
          revision = data;
        } else {
          refineError = formatFriendlyError(
            data.detail || "微调失败，请重试。",
            response?.status,
            { errorCode: data.code, retryAfterSeconds: response?.retryAfterSeconds }
          );
        }
      } catch (err) {
        refineError = formatFriendlyError(err?.message || "微调失败，请重试。");
      }
      if (revision) {
        refinements.delete(rootId);
        syncRevision(revision, historyRevisions);
      } else {
        refinements.set(rootId, { ...draft, refineError });
      }
      emit("refinement_finished", { rootId, revision, refineError });
      return { ok: Boolean(revision), revision, refineError };
    }

    function abortSourcePreview(item) {
      const queuedIdx = pendingPreviewItems.indexOf(item);
      if (queuedIdx !== -1) {
        pendingPreviewItems.splice(queuedIdx, 1);
      }
      if (item && item.previewAbortController) {
        item.previewAbortController.abort();
        item.previewAbortController = null;
      }
    }

    function enqueueSourcePreview(item) {
      if (!item || item.previewStatus !== "loading") return;
      if (pendingPreviewItems.includes(item) || item.previewAbortController) return;
      pendingPreviewItems.push(item);
      pumpSourcePreviewQueue();
    }

    function pumpSourcePreviewQueue() {
      while (
        activePreviewRequests < previewConcurrency &&
        pendingPreviewItems.length > 0
      ) {
        const item = pendingPreviewItems.shift();
        if (!item || item.previewStatus !== "loading") continue;
        if (!items.includes(item)) continue;
        void fetchSourcePreview(item);
      }
    }

    async function fetchSourcePreview(item) {
      const controller = new AbortController();
      item.previewAbortController = controller;
      activePreviewRequests += 1;
      let candidateUrl = "";
      try {
        if (typeof adapters.fetchSourcePreview !== "function") {
          throw new Error("fetchSourcePreview adapter is not configured");
        }
        const blob = await adapters.fetchSourcePreview(item, controller.signal);
        if (controller.signal.aborted || !items.includes(item)) {
          return;
        }
        candidateUrl = createObjectUrl(blob);
        if (typeof adapters.verifyPreviewUrl === "function") {
          await adapters.verifyPreviewUrl(candidateUrl, controller.signal);
        }
        if (controller.signal.aborted || !items.includes(item)) {
          revokeObjectUrl(candidateUrl);
          candidateUrl = "";
          return;
        }
        if (item.previewUrl) {
          revokeObjectUrl(item.previewUrl);
        }
        item.previewUrl = candidateUrl;
        candidateUrl = "";
        item.previewStatus = "ready";
        emit("item", { uid: item.uid, reason: "preview_ready" });
      } catch (err) {
        if (candidateUrl) {
          revokeObjectUrl(candidateUrl);
          candidateUrl = "";
        }
        if (controller.signal.aborted || (err && err.name === "AbortError")) {
          return;
        }
        if (!items.includes(item)) {
          return;
        }
        item.previewStatus = "error";
        emit("item", { uid: item.uid, reason: "preview_error" });
      } finally {
        if (item.previewAbortController === controller) {
          item.previewAbortController = null;
        }
        activePreviewRequests = Math.max(0, activePreviewRequests - 1);
        pumpSourcePreviewQueue();
      }
    }

    function markPreviewError(uid) {
      const item = findItem(uid);
      if (!item || item.previewStatus === "error") return false;
      if (item.previewUrl) {
        revokeObjectUrl(item.previewUrl);
        item.previewUrl = "";
      }
      item.previewStatus = "error";
      emit("item", { uid: item.uid, reason: "preview_error" });
      return true;
    }

    function addFiles(fileList) {
      const validFiles = Array.from(fileList || []).filter((file) =>
        isSupportedSourceImageFile(file)
      );
      if (!validFiles.length) {
        return { added: [] };
      }
      const added = [];
      for (const file of validFiles) {
        const requiresServerPreview = needsServerPreview(file);
        const previewUrl = requiresServerPreview ? "" : createObjectUrl(file);
        const name = file.name || `粘贴图片_${++pasteCounter}.png`;
        uidCounter += 1;
        const item = {
          uid: `item_${uidCounter}_${Math.random().toString(36).slice(2, 8)}`,
          file,
          name,
          previewUrl,
          previewStatus: requiresServerPreview ? "loading" : "ready",
          previewAbortController: null,
          status: "pending",
          startedAt: null,
          result: null,
          revisions: [],
          get activeRevisionId() {
            return this.result?.id ?? null;
          },
          error: "",
        };
        items.push(item);
        added.push(item);
      }
      emit("items_added", { uids: added.map((entry) => entry.uid) });
      for (const item of added) {
        if (item.previewStatus === "loading") {
          enqueueSourcePreview(item);
        }
      }
      return { added: added.map((entry) => ({ ...entry })) };
    }

    function removeItem(uid) {
      const index = items.findIndex((entry) => entry.uid === uid);
      if (index === -1) return null;
      const [removed] = items.splice(index, 1);
      abortSourcePreview(removed);
      emit("item_removed", { uid: removed.uid, index });
      return {
        item: removed,
        index,
        disposePreview() {
          if (!items.some((entry) => entry.uid === removed.uid) && removed.previewUrl) {
            revokeObjectUrl(removed.previewUrl);
            removed.previewUrl = "";
          }
        },
      };
    }

    function restoreItem(removed, index) {
      if (!removed) return false;
      if (items.some((entry) => entry.uid === removed.uid)) return false;
      items.splice(Math.min(Math.max(0, index), items.length), 0, removed);
      emit("items_restored", { uid: removed.uid });
      if (removed.previewStatus === "loading") {
        enqueueSourcePreview(removed);
      }
      return true;
    }

    function clearBatch() {
      if (isBatchRunning) return { cleared: false, reason: "running" };
      for (const item of items) {
        abortSourcePreview(item);
        if (item.previewUrl) {
          revokeObjectUrl(item.previewUrl);
          item.previewUrl = "";
        }
      }
      items = [];
      emit("batch_cleared");
      return { cleared: true };
    }

    function requestStop() {
      if (!isBatchRunning) return false;
      stopRequested = true;
      emit("stop_requested");
      return true;
    }

    async function processOneItem(item, promptText) {
      item.status = "running";
      item.startedAt = now();
      item.error = "";
      emit("item", { uid: item.uid, reason: "running" });
      try {
        if (typeof adapters.generateImage !== "function") {
          throw new Error("generateImage adapter is not configured");
        }
        const validatedSettings = sanitizeSettings(settings, globalDefaults, modelCatalog);
        settings = validatedSettings;
        const response = await adapters.generateImage({
          item,
          file: item.file,
          prompt: promptText,
          settings: { ...validatedSettings },
        });
        const data = response && response.data && typeof response.data === "object"
          ? response.data
          : {};
        if (data.balance) {
          applyBalanceSnapshot(data.balance);
          if (data.balance.disabled && isBatchRunning) {
            stopRequested = true;
          }
        }
        if (!response || !response.ok) {
          const statusCode = response ? Number(response.status || 0) : 0;
          if (statusCode === 402 && isBatchRunning) {
            stopRequested = true;
          }
          item.status = "error";
          item.error = formatFriendlyError(
            data.detail || `请求失败 (${statusCode})`,
            statusCode,
            {
              retryAfterSeconds: response ? response.retryAfterSeconds : null,
              errorCode: data.code,
            }
          );
          return;
        }
        item.status = "done";
        item.revisions = [data];
        item.result = data;
      } catch (err) {
        item.status = "error";
        item.error = formatFriendlyError(err && err.message ? err.message : "未知错误");
      } finally {
        item.startedAt = null;
        emit("item", { uid: item.uid, reason: item.status });
      }
    }

    async function runItem(uid, { prompt }) {
      if (isGenerationDisabled()) return { skipped: true, reason: "disabled" };
      const trimmedPrompt = String(prompt || "").trim();
      if (!trimmedPrompt) return { skipped: true, reason: "empty_prompt" };
      const item = findItem(uid);
      if (!item || item.status === "running") {
        return { skipped: true, reason: "unavailable" };
      }
      await processOneItem(item, trimmedPrompt);
      return { skipped: false, status: item.status };
    }

    async function runBatch({ prompt, rerunAll = false, retryFailedOnly = false } = {}) {
      if (isBatchRunning) {
        return { skipped: true, reason: "already_running" };
      }
      if (isGenerationDisabled()) {
        return { skipped: true, reason: "disabled" };
      }
      const trimmedPrompt = String(prompt || "").trim();
      if (!trimmedPrompt) {
        return { skipped: true, reason: "empty_prompt" };
      }

      if (retryFailedOnly) {
        for (const item of items) {
          if (item.status === "error") {
            item.status = "pending";
            item.error = "";
          }
        }
        emit("items_reset");
      }

      let targets = items.filter(
        (item) => item.status === "pending" || item.status === "error"
      );
      if (targets.length === 0 && rerunAll && items.length > 0) {
        for (const item of items) {
          item.status = "pending";
          item.error = "";
        }
        emit("items_reset");
        targets = items.slice();
      }
      if (targets.length === 0) {
        return { skipped: true, reason: "no_targets" };
      }

      const startedAt = now();
      const validatedSettings = sanitizeSettings(settings, globalDefaults, modelCatalog);
      settings = validatedSettings;
      const concurrency = validatedSettings.concurrency;
      let cursor = 0;

      isBatchRunning = true;
      stopRequested = false;
      emit("batch_started");

      async function worker() {
        while (!stopRequested && !isGenerationDisabled()) {
          const currentIndex = cursor++;
          if (currentIndex >= targets.length) break;
          await processOneItem(targets[currentIndex], trimmedPrompt);
        }
      }

      const workerCount = Math.min(concurrency, targets.length);
      await Promise.all(Array.from({ length: workerCount }, () => worker()));

      await refreshBalance();
      const stoppedForBalance = isGenerationDisabled();
      const elapsedSec = Number(((now() - startedAt) / 1000).toFixed(1));
      const doneCount = targets.filter((entry) => entry.status === "done").length;
      const costUsd = targets.reduce(
        (sum, entry) =>
          sum +
          (entry.result && Number.isFinite(Number(entry.result.cost_usd))
            ? Number(entry.result.cost_usd)
            : 0),
        0
      );

      isBatchRunning = false;
      stopRequested = false;
      emit("batch_finished");

      return {
        skipped: false,
        stoppedForBalance,
        doneCount,
        totalCount: targets.length,
        elapsedSec,
        costUsd,
      };
    }

    function getSettings() {
      return { ...settings };
    }

    function updateSettings(partial) {
      const merged = { ...settings, ...(partial || {}) };
      settings = sanitizeSettings(merged, settings, modelCatalog);
      emit("settings", settings);
      return { ...settings };
    }

    function revertToGlobalDefaults() {
      settings = sanitizeSettings(globalDefaults, factoryDefaults, modelCatalog);
      emit("settings", settings);
      return { ...settings };
    }

    function resetToFactoryDefaults() {
      settings = sanitizeSettings(factoryDefaults, factoryDefaults, modelCatalog);
      emit("settings", settings);
      return { ...settings };
    }

    async function loadConfig() {
      isConfigLoaded = false;
      modelCatalog = [];
      emit("config_loading");
      if (typeof adapters.fetchConfig !== "function") {
        return { ok: false, error: new Error("fetchConfig adapter is not configured") };
      }
      try {
        const config = await adapters.fetchConfig();
        builtInPresets = Array.isArray(config.presets) ? config.presets.slice() : [];
        modelCatalog = Array.isArray(config.models) ? config.models.slice() : [];
        factoryDefaults = sanitizeSettings(
          coerceSettingsFromApi(config.factory_defaults, DEFAULT_FACTORY_SETTINGS),
          DEFAULT_FACTORY_SETTINGS,
          modelCatalog
        );
        globalDefaults = sanitizeSettings(
          coerceSettingsFromApi(config.global_defaults, factoryDefaults),
          factoryDefaults,
          modelCatalog
        );
        settings = { ...globalDefaults };
        apiConfigured = config.api_configured !== false;
        isConfigLoaded = true;
        if (config.balance && typeof config.balance === "object") {
          balance = { ...config.balance };
        }
        emit("config_loaded", config);
        return { ok: true, config };
      } catch (err) {
        emit("config_error", err);
        return { ok: false, error: err };
      }
    }

    async function saveGlobalDefaults() {
      if (isSavingGlobalDefaults || !isConfigLoaded) {
        return { ok: false, skipped: true };
      }
      if (typeof adapters.saveGlobalDefaults !== "function") {
        return { ok: false, error: new Error("saveGlobalDefaults adapter is not configured") };
      }
      const snapshotSettings = sanitizeSettings(settings, globalDefaults, modelCatalog);
      settings = snapshotSettings;
      isSavingGlobalDefaults = true;
      emit("settings_saving");
      try {
        const data = await adapters.saveGlobalDefaults(
          serializeSettingsForApi(snapshotSettings)
        );
        globalDefaults = sanitizeSettings(
          coerceSettingsFromApi(data && data.global_defaults, snapshotSettings),
          snapshotSettings,
          modelCatalog
        );
        return { ok: true, globalDefaults: { ...globalDefaults } };
      } catch (err) {
        return {
          ok: false,
          error: err,
          message: err && err.message ? err.message : "保存全局默认失败，请稍后重试",
        };
      } finally {
        isSavingGlobalDefaults = false;
        emit("settings_saved");
      }
    }

    async function exportToZip() {
      const filenames = getCompletedItems().map((entry) => entry.result.filename);
      if (!filenames.length || isExporting) {
        return { mode: "zip", skipped: true, count: 0 };
      }
      if (typeof adapters.exportZip !== "function") {
        throw new Error("exportZip adapter is not configured");
      }
      isExporting = true;
      exportProgressText = "打包中...";
      emit("export_started", { mode: "zip" });
      try {
        await adapters.exportZip(filenames);
        return { mode: "zip", count: filenames.length };
      } finally {
        isExporting = false;
        exportProgressText = "";
        emit("export_finished", { mode: "zip" });
      }
    }

    async function exportToFolder() {
      if (isExporting || !supportsFolderExport()) {
        return { mode: "folder", skipped: true };
      }
      const completed = getCompletedItems().map((item) => ({ ...item }));
      if (completed.length < 2) {
        return { mode: "folder", skipped: true };
      }
      if (
        typeof adapters.pickDirectory !== "function" ||
        typeof adapters.fetchExportBlob !== "function"
      ) {
        throw new Error("Folder export adapters are not configured");
      }
      isExporting = true;
      exportProgressText = "选择文件夹...";
      emit("export_started", { mode: "folder" });
      try {
        const summary = await exportItemsToDirectory(completed, {
          pickDirectory: () => adapters.pickDirectory(),
          fetchBlob: (item) => adapters.fetchExportBlob(item),
          onProgress: ({ current, total, exportName }) => {
            exportProgressText = `保存中 ${current}/${total}...`;
            emit("export_progress", { current, total, exportName });
          },
        });
        return { mode: "folder", ...summary };
      } finally {
        isExporting = false;
        exportProgressText = "";
        emit("export_finished", { mode: "folder" });
      }
    }

    async function exportPrimary() {
      if (isExporting) return { skipped: true };
      const completed = getCompletedItems();
      if (!completed.length) return { skipped: true };
      const exportMode = resolvePrimaryExportMode(
        completed.length,
        supportsFolderExport()
      );
      try {
        if (exportMode === "single") {
          const onlyResult = completed[0].result;
          const exportName = deriveExportFilename(onlyResult);
          if (typeof adapters.downloadSingle === "function") {
            adapters.downloadSingle(onlyResult.url, exportName);
          }
          return { mode: "single", exportName, url: onlyResult.url };
        }
        if (exportMode === "folder") {
          return await exportToFolder();
        }
        return await exportToZip();
      } catch (err) {
        if (err && typeof err === "object") {
          try {
            err.exportMode = exportMode;
          } catch {
            // ignore non-extensible errors
          }
        }
        throw err;
      }
    }

    return {
      subscribe,
      getSnapshot,
      getSettings,
      updateSettings,
      revertToGlobalDefaults,
      resetToFactoryDefaults,
      loadConfig,
      saveGlobalDefaults,
      applyBalanceSnapshot,
      refreshBalance,
      setActiveTab,
      findItem,
      getCompletedItems,
      selectRevision,
      syncHistoryLineages,
      getRefinementState,
      getRetryParentId,
      getRefinementForm,
      runRefinement,
      addFiles,
      removeItem,
      restoreItem,
      clearBatch,
      markPreviewError,
      requestStop,
      runItem,
      runBatch,
      exportToZip,
      exportToFolder,
      exportPrimary,
      isGenerationDisabled,
    };
  }

  return {
    createBatchController,
    revisionRootId,
    mergeHistoryRevision,
    resolvePrimaryExportMode,
    computeToolbarState,
    isPromptModified,
    computePromptDisclosureState,
    formatEditInstructionLengthWarning,
    computeComparePromptState,
    computeMobileDockState,
    formatUsd,
    formatCompactBalanceLabel,
    hasCustomAdvancedSettings,
    computeAdvancedDrawerState,
    shouldConfirmClearBatch,
    formatResultSummary,
    estimateUnitCostUsd,
    estimateBatchCostUsd,
    formatQualityOptionLabel,
    formatExportSizeLabel,
    formatFriendlyError,
    isStaleBalanceSnapshot,
    isSupportedSourceImageFile,
    needsServerPreview,
    hasReadySourcePreview,
    deriveExportFilename,
    planBatchExportNames,
    exportItemsToDirectory,
  };
});
