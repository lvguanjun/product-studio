from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

import pytest
from fastapi.testclient import TestClient

from product_studio.app import STATIC_DIR
from product_studio.balance import BalanceConfig

UI_LOGIC_PATH = STATIC_DIR / "ui_logic.js"


def _run_node_eval(expression: str) -> Any:
    script = (
        f"const ui = require({json.dumps(str(UI_LOGIC_PATH))});\n"
        f"const result = ({expression});\n"
        "process.stdout.write(JSON.stringify(result));\n"
    )
    completed = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"Node evaluation failed (code {completed.returncode}): {completed.stderr}"
        )
    return json.loads(completed.stdout)


def _compute_toolbar_state(**overrides: Any) -> dict[str, Any]:
    payload = {
        "total": 0,
        "doneCount": 0,
        "pendingCount": 0,
        "runningCount": 0,
        "errorCount": 0,
        "isBatchRunning": False,
        "stopRequested": False,
        "generationDisabled": False,
        "apiConfigured": True,
        **overrides,
    }
    return _run_node_eval(f"ui.computeToolbarState({json.dumps(payload)})")


@pytest.mark.node
def test_toolbar_state_highlights_generate_when_pending_items_exist() -> None:
    state = _compute_toolbar_state(total=3, doneCount=1, pendingCount=2)
    assert state["runButton"]["variant"] == "primary"
    assert state["runButton"]["label"] == "开始批量生成 (2 张待处理)"
    assert not state["runButton"]["disabled"]
    assert state["exportButton"]["variant"] == "secondary"
    assert not state["exportButton"]["disabled"]
    assert not state["retryFailedVisible"]


@pytest.mark.node
def test_toolbar_state_switches_primary_highlight_to_export_when_all_done() -> None:
    state = _compute_toolbar_state(total=4, doneCount=4)
    assert state["runButton"]["variant"] == "secondary"
    assert state["runButton"]["label"] == "重新生成全部 (4 张)"
    assert not state["runButton"]["disabled"]
    assert state["exportButton"]["variant"] == "primary"
    assert not state["exportButton"]["disabled"]


@pytest.mark.node
def test_toolbar_state_running_and_stopping_labels() -> None:
    running = _compute_toolbar_state(
        total=5, doneCount=2, pendingCount=2, runningCount=1, isBatchRunning=True
    )
    assert running["runButton"]["variant"] == "danger"
    assert running["runButton"]["label"] == "停止剩余任务 (2/5)"
    assert not running["runButton"]["disabled"]
    assert running["exportButton"]["variant"] == "secondary"

    stopping = _compute_toolbar_state(
        total=5,
        doneCount=2,
        pendingCount=2,
        runningCount=1,
        isBatchRunning=True,
        stopRequested=True,
    )
    assert stopping["runButton"]["label"] == "正在停止..."


@pytest.mark.node
def test_toolbar_state_handles_single_item_running_without_batch_mode() -> None:
    mid_run = _compute_toolbar_state(total=2, doneCount=1, runningCount=1)
    assert mid_run["runButton"]["disabled"]
    assert mid_run["runButton"]["label"] == "生成中... (1 张)"
    assert mid_run["exportButton"]["variant"] == "secondary"

    only_running = _compute_toolbar_state(total=1, doneCount=0, runningCount=1)
    assert only_running["runButton"]["disabled"]
    assert only_running["runButton"]["label"] == "生成中... (1 张)"
    assert only_running["exportButton"]["disabled"]


@pytest.mark.node
def test_toolbar_state_disabled_generation_promotes_export_when_results_exist() -> None:
    state = _compute_toolbar_state(
        total=3, doneCount=2, pendingCount=1, generationDisabled=True
    )
    assert state["runButton"]["disabled"]
    assert state["runButton"]["label"] == "余额不足，已禁用生图"
    assert state["exportButton"]["variant"] == "primary"
    assert not state["exportButton"]["disabled"]


@pytest.mark.node
def test_prompt_modified_detection() -> None:
    preset_prompt = "Extract only the main product"
    assert not _run_node_eval(
        f"ui.isPromptModified({json.dumps(preset_prompt)}, {json.dumps(preset_prompt)})"
    )
    assert not _run_node_eval(
        f"ui.isPromptModified({json.dumps('  ' + preset_prompt + '  ')}, {json.dumps(preset_prompt)})"
    )
    assert _run_node_eval(
        f"ui.isPromptModified({json.dumps(preset_prompt + ' keep shadow')}, {json.dumps(preset_prompt)})"
    )


@pytest.mark.node
def test_advanced_drawer_three_tier_state() -> None:
    factory = {
        "model": "gpt-image-2.5-sunburst",
        "quality": "medium",
        "concurrency": 2,
        "exportSize": "1000x1000",
        "exportFormat": "png",
    }
    global_defaults = {**factory, "quality": "high", "concurrency": 3}

    # Current matches server Global Defaults (but differs from factory defaults)
    synced = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(global_defaults)}, {json.dumps(global_defaults)}, {json.dumps(factory)})"
    )
    assert synced == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": True,
    }

    # Temporary session override on current page
    session_edit = {**global_defaults, "exportFormat": "webp"}
    dirty = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(session_edit)}, {json.dumps(global_defaults)}, {json.dumps(factory)})"
    )
    assert dirty == {
        "hasUnsavedChanges": True,
        "canSaveGlobalDefaults": True,
        "canRevertToGlobal": True,
        "canResetToFactory": True,
    }

    # Resetting form back to factory defaults while server Global Defaults still differ
    reset_to_factory = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(factory)}, {json.dumps(global_defaults)}, {json.dumps(factory)})"
    )
    assert reset_to_factory == {
        "hasUnsavedChanges": True,
        "canSaveGlobalDefaults": True,
        "canRevertToGlobal": True,
        "canResetToFactory": False,
    }

    # All three tiers equal
    all_default = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(factory)}, {json.dumps(factory)}, {json.dumps(factory)})"
    )
    assert all_default == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": False,
    }

    # While saving, only save button is disabled; form-only actions remain available
    saving = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(session_edit)}, {json.dumps(global_defaults)}, {json.dumps(factory)}, {{ isSaving: true }})"
    )
    assert saving["hasUnsavedChanges"] is True
    assert saving["canSaveGlobalDefaults"] is False
    assert saving["canRevertToGlobal"] is True
    assert saving["canResetToFactory"] is True

    # Before /api/config finishes loading, save/revert/reset and dirty dot stay off
    before_load = _run_node_eval(
        f"ui.computeAdvancedDrawerState({json.dumps(session_edit)}, {json.dumps(factory)}, {json.dumps(factory)}, {{ isConfigLoaded: false }})"
    )
    assert before_load == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": False,
    }


@pytest.mark.node
def test_clear_queue_only_confirms_when_completed_items_exist() -> None:
    assert not _run_node_eval(
        'ui.shouldConfirmClearQueue([{status: "pending"}, {status: "error"}])'
    )
    assert _run_node_eval(
        'ui.shouldConfirmClearQueue([{status: "pending"}, {status: "done"}])'
    )


@pytest.mark.node
def test_result_meta_summary_shows_cost_and_omits_technical_noise() -> None:
    summary = _run_node_eval(
        """ui.formatResultSummary({
            output_size: "1000x1000",
            size_kb: 245.6,
            elapsed: 8.4,
            model: "gpt-image-2.5-sunburst",
            quality: "medium",
            cost_usd: 0.042,
            usage: { total_tokens: 1500 },
            preprocess: { orig_size: "1200x2600", processed_size: "1024x1024", actions: ["长截图裁取"] }
        })"""
    )
    assert "1000x1000" in summary
    assert "245.6 KB" in summary
    assert "8.4s" in summary
    assert "约 $0.042" in summary
    assert "tokens" not in summary.lower()
    assert "预处理" not in summary
    assert "gpt-image" not in summary


@pytest.mark.node
def test_batch_cost_estimation_and_friendly_errors_without_preprocess_tags() -> None:
    models_json = json.dumps(
        [
            {
                "id": "gpt-image-2.5-sunburst",
                "label": "gpt-image-2.5-sunburst（默认推荐）",
                "unit_estimates_usd": {"low": 0.015, "medium": 0.04, "high": 0.12},
            },
            {
                "id": "gpt-image-2.6-sunburst",
                "label": "gpt-image-2.6-sunburst（精细编辑）",
                "unit_estimates_usd": {"low": 0.035, "medium": 0.07, "high": 0.12},
            },
            {
                "id": "gpt-image-2.6-flare",
                "label": "gpt-image-2.6-flare（快速迭代）",
                "unit_estimates_usd": {"low": 0.035, "medium": 0.07, "high": 0.12},
            },
        ]
    )

    assert (
        _run_node_eval('ui.estimateUnitCostUsd("gpt-image-2.5-sunburst", "medium", [])')
        is None
    )
    assert (
        _run_node_eval(
            'ui.estimateBatchCostUsd(5, "gpt-image-2.5-sunburst", "medium", [])'
        )
        is None
    )
    assert (
        _run_node_eval(
            'ui.formatQualityOptionLabel("gpt-image-2.5-sunburst", "low", [])'
        )
        == "low（快速省钱）"
    )
    assert (
        _run_node_eval(
            'ui.formatQualityOptionLabel("gpt-image-2.5-sunburst", "medium", [])'
        )
        == "medium（主力推荐）"
    )
    assert (
        _run_node_eval(
            'ui.formatQualityOptionLabel("gpt-image-2.5-sunburst", "high", [])'
        )
        == "high（最高细节）"
    )

    est = _run_node_eval(
        f'ui.estimateBatchCostUsd(5, "gpt-image-2.5-sunburst", "medium", {models_json})'
    )
    assert est == pytest.approx(0.2, abs=1e-3)
    est_26_low = _run_node_eval(
        f'ui.estimateBatchCostUsd(4, "gpt-image-2.6-sunburst", "low", {models_json})'
    )
    assert est_26_low == pytest.approx(0.14, abs=1e-3)
    est_26_med = _run_node_eval(
        f'ui.estimateBatchCostUsd(5, "gpt-image-2.6-flare", "medium", {models_json})'
    )
    assert est_26_med == pytest.approx(0.35, abs=1e-3)
    est_26_high = _run_node_eval(
        f'ui.estimateBatchCostUsd(2, "gpt-image-2.6-sunburst", "high", {models_json})'
    )
    assert est_26_high == pytest.approx(0.24, abs=1e-3)

    retired_est = _run_node_eval(
        f'ui.estimateUnitCostUsd("gpt-image-1-mini", "low", {models_json})'
    )
    assert retired_est is None
    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("gpt-image-1-mini", "low", {models_json})'
        )
        == "low（快速省钱）"
    )

    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("gpt-image-2.5-sunburst", "low", {models_json})'
        )
        == "low（快速省钱 · 约 $0.015/张）"
    )
    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("gpt-image-2.6-sunburst", "low", {models_json})'
        )
        == "low（快速省钱 · 约 $0.035/张）"
    )
    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("gpt-image-2.6-flare", "medium", {models_json})'
        )
        == "medium（主力推荐 · 约 $0.07/张）"
    )
    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("gpt-image-2.6-flare", "high", {models_json})'
        )
        == "high（最高细节 · 约 $0.12/张）"
    )

    custom_models_json = json.dumps(
        [
            {
                "id": "custom-model",
                "label": "custom-model",
                "unit_estimates_usd": {"low": 0.025, "medium": 0.055, "high": 0.15},
            }
        ]
    )
    assert _run_node_eval(
        f'ui.estimateBatchCostUsd(2, "custom-model", "medium", {custom_models_json})'
    ) == pytest.approx(0.11, abs=1e-3)
    assert (
        _run_node_eval(
            f'ui.formatQualityOptionLabel("custom-model", "low", {custom_models_json})'
        )
        == "low（快速省钱 · 约 $0.025/张）"
    )

    assert _run_node_eval("typeof ui.formatPreprocessTags") == "undefined"

    friendly = _run_node_eval(
        'ui.formatFriendlyError("API 返回错误 (429): rate limit", 429)'
    )
    assert "429" in friendly
    assert "并发" in friendly

    friendly_with_wait = _run_node_eval(
        'ui.formatFriendlyError("API 返回错误 (429): rate limit", 429, { retryAfterSeconds: 12 })'
    )
    assert "429" in friendly_with_wait
    assert "12 秒" in friendly_with_wait
    assert "重试失败项" in friendly_with_wait

    friendly_immediate = _run_node_eval(
        'ui.formatFriendlyError("API 返回错误 (429): rate limit", 429, { retryAfterSeconds: 0 })'
    )
    assert "429" in friendly_immediate
    assert "立即重试失败项" in friendly_immediate

    friendly_with_1401_in_text = _run_node_eval(
        'ui.formatFriendlyError("API 返回错误 (429): Limit 1401 requests exceeded", 429, { errorCode: "UPSTREAM_RATE_LIMITED", retryAfterSeconds: 5 })'
    )
    assert "429" in friendly_with_1401_in_text
    assert "5 秒" in friendly_with_1401_in_text
    assert "鉴权" not in friendly_with_1401_in_text

    friendly_quota = _run_node_eval(
        'ui.formatFriendlyError("API 返回错误 (429): Billing limit 1401 reached", 429, { errorCode: "INSUFFICIENT_QUOTA" })'
    )
    assert "额度" in friendly_quota or "余额" in friendly_quota
    assert "并发" not in friendly_quota
    assert "鉴权" not in friendly_quota

    friendly_queue_timeout = _run_node_eval(
        'ui.formatFriendlyError("上游排队或限流冷却等待超时，请约 15 秒后重试", 429, { errorCode: "UPSTREAM_QUEUE_TIMEOUT", retryAfterSeconds: 15 })'
    )
    assert "排队" in friendly_queue_timeout
    assert "15 秒" in friendly_queue_timeout


@pytest.mark.node
def test_derive_export_filename_and_plan_batch_export_names() -> None:
    assert (
        _run_node_eval('ui.deriveExportFilename("a1b2c3d4e5f6_SKU_1_white.png")')
        == "SKU_1_white.png"
    )
    assert (
        _run_node_eval(
            'ui.deriveExportFilename({ filename: "111111111111_old_white.png", export_filename: "custom_white.png" })'
        )
        == "custom_white.png"
    )
    assert _run_node_eval('ui.deriveExportFilename("plain.png")') == "plain.png"

    planned = _run_node_eval(
        """ui.planBatchExportNames(
            [
                { id: 1, result: { filename: "aaaaaaaaaaaa_mug_white.png" } },
                { id: 2, result: { filename: "bbbbbbbbbbbb_MUG_white.png" } },
                { id: 3, result: { filename: "cccccccccccc_cup_white.jpg" } }
            ],
            ["mug_white.png", "mug_white_2.png"]
        ).map((entry) => ({ id: entry.item.id, exportName: entry.exportName }))"""
    )
    assert planned == [
        {"id": 1, "exportName": "mug_white_3.png"},
        {"id": 2, "exportName": "MUG_white_4.png"},
        {"id": 3, "exportName": "cup_white.jpg"},
    ]


@pytest.mark.node
def test_toolbar_state_prioritizes_folder_export_when_supported_and_falls_back_to_zip() -> (
    None
):
    assert _run_node_eval("ui.resolvePrimaryExportMode(0, true)") == "folder"
    assert _run_node_eval("ui.resolvePrimaryExportMode(0, false)") == "zip"
    assert _run_node_eval("ui.resolvePrimaryExportMode(1, true)") == "single"
    assert _run_node_eval("ui.resolvePrimaryExportMode(1, false)") == "single"
    assert _run_node_eval("ui.resolvePrimaryExportMode(3, true)") == "folder"
    assert _run_node_eval("ui.resolvePrimaryExportMode(3, false)") == "zip"

    empty_with_folder = _compute_toolbar_state(
        total=3, doneCount=0, pendingCount=3, supportsFolderExport=True
    )
    assert empty_with_folder["exportButton"]["mode"] == "folder"
    assert empty_with_folder["exportButton"]["label"] == "保存到文件夹"
    assert empty_with_folder["exportButton"]["disabled"]
    assert not empty_with_folder["exportSplitVisible"]
    assert empty_with_folder["exportSplitDisabled"]

    empty_without_folder = _compute_toolbar_state(
        total=3, doneCount=0, pendingCount=3, supportsFolderExport=False
    )
    assert empty_without_folder["exportButton"]["mode"] == "zip"
    assert empty_without_folder["exportButton"]["label"] == "打包下载 ZIP"
    assert empty_without_folder["exportButton"]["disabled"]
    assert not empty_without_folder["exportSplitVisible"]
    assert empty_without_folder["exportSplitDisabled"]

    single_done = _compute_toolbar_state(
        total=1, doneCount=1, supportsFolderExport=True
    )
    assert single_done["exportButton"]["mode"] == "single"
    assert single_done["exportButton"]["label"] == "下载图片 (1 张)"
    assert single_done["exportButton"]["variant"] == "primary"
    assert not single_done["exportButton"]["disabled"]
    assert not single_done["exportSplitVisible"]
    assert single_done["exportSplitDisabled"]

    multi_with_folder = _compute_toolbar_state(
        total=3, doneCount=2, pendingCount=1, supportsFolderExport=True
    )
    assert multi_with_folder["exportButton"]["mode"] == "folder"
    assert multi_with_folder["exportButton"]["label"] == "保存到文件夹 (2 张)"
    assert not multi_with_folder["exportButton"]["disabled"]
    assert multi_with_folder["exportSplitVisible"]
    assert not multi_with_folder["exportSplitDisabled"]

    multi_without_folder = _compute_toolbar_state(
        total=3, doneCount=3, supportsFolderExport=False
    )
    assert multi_without_folder["exportButton"]["mode"] == "zip"
    assert multi_without_folder["exportButton"]["label"] == "打包下载 ZIP (3 张)"
    assert not multi_without_folder["exportSplitVisible"]
    assert multi_without_folder["exportSplitDisabled"]

    exporting_while_running = _compute_toolbar_state(
        total=4,
        doneCount=2,
        pendingCount=1,
        runningCount=1,
        isBatchRunning=True,
        supportsFolderExport=True,
        isExporting=True,
    )
    assert not exporting_while_running["runButton"]["disabled"]
    assert exporting_while_running["exportButton"]["disabled"]
    assert exporting_while_running["exportSplitDisabled"]


@pytest.mark.node
def test_export_items_to_directory_avoids_overwrites_tracks_progress_and_tolerates_partial_failure() -> (
    None
):
    script = f"""
    const ui = require({json.dumps(str(UI_LOGIC_PATH))});
    async function main() {{
      const written = {{}};
      const removed = [];
      const progressEvents = [];
      const existing = ["mug_white.png"];
      const fakeDir = {{
        name: "AliExpressMain",
        async *keys() {{
          for (const name of existing) yield name;
        }},
        async getFileHandle(name, opts) {{
          if (!opts || !opts.create) throw new Error("expected create: true");
          return {{
            async createWritable() {{
              let chunks = [];
              return {{
                async write(data) {{
                  if (data === "write-fail") throw new Error("disk full");
                  chunks.push(data);
                }},
                async close() {{ written[name] = chunks.join(""); }},
                async abort() {{ chunks = []; }},
              }};
            }},
          }};
        }},
        async removeEntry(name) {{
          removed.push(name);
        }},
      }};

      const items = [
        {{ uid: "1", result: {{ filename: "aaaaaaaaaaaa_mug_white.png", url: "/api/outputs/1" }} }},
        {{ uid: "2", result: {{ filename: "bbbbbbbbbbbb_fail_white.png", url: "/api/outputs/2" }} }},
        {{ uid: "3", result: {{ filename: "cccccccccccc_mug_white.png", url: "/api/outputs/3" }} }},
        {{ uid: "4", result: {{ filename: "dddddddddddd_disk_white.png", url: "/api/outputs/4" }} }},
      ];

      const summary = await ui.exportItemsToDirectory(items, {{
        pickDirectory: async () => fakeDir,
        fetchBlob: async (item) => {{
          if (item.uid === "2") throw new Error("network error");
          if (item.uid === "4") return "write-fail";
          return "bytes-" + item.uid;
        }},
        onProgress: (evt) => progressEvents.push(evt),
      }});

      const abortSummary = await ui.exportItemsToDirectory(items, {{
        pickDirectory: async () => {{
          const err = new Error("user cancelled");
          err.name = "AbortError";
          throw err;
        }},
        fetchBlob: async () => "never",
      }});

      process.stdout.write(JSON.stringify({{ summary, written, removed, progressEvents, abortSummary }}));
    }}
    main().catch((err) => {{ console.error(err); process.exit(1); }});
    """
    completed = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    data = json.loads(completed.stdout)

    assert data["summary"]["cancelled"] is False
    assert data["summary"]["folderName"] == "AliExpressMain"
    assert data["summary"]["saved"] == 2
    assert data["summary"]["failed"] == 2
    assert data["summary"]["total"] == 4
    assert data["written"] == {
        "mug_white_2.png": "bytes-1",
        "mug_white_3.png": "bytes-3",
    }
    assert data["removed"] == ["disk_white.png"]
    assert [evt["current"] for evt in data["progressEvents"]] == [1, 2, 3, 4]
    assert data["abortSummary"]["cancelled"] is True
    assert data["abortSummary"]["saved"] == 0


@pytest.mark.node
def test_prompt_disclosure_state_defaults_collapsed_and_tracks_modification() -> None:
    collapsed_clean = _run_node_eval(
        """ui.computePromptDisclosureState({
            isOpen: false,
            currentText: "Pure white background",
            presetPrompt: "Pure white background",
            presetName: "速卖通白底主图（推荐）",
        })"""
    )
    assert collapsed_clean == {
        "isModified": False,
        "charCount": 21,
        "summaryPresetName": "速卖通白底主图（推荐）",
        "toggleActionLabel": "展开",
    }

    collapsed_dirty = _run_node_eval(
        """ui.computePromptDisclosureState({
            isOpen: false,
            currentText: "Pure white background with soft shadow",
            presetPrompt: "Pure white background",
            presetName: "速卖通白底主图（推荐）",
        })"""
    )
    assert collapsed_dirty["isModified"] is True
    assert collapsed_dirty["charCount"] == 38
    assert collapsed_dirty["toggleActionLabel"] == "展开"

    empty_prompt = _run_node_eval(
        """ui.computePromptDisclosureState({
            isOpen: true,
            currentText: "   ",
            presetPrompt: "Pure white background",
            presetName: "",
        })"""
    )
    assert empty_prompt["isModified"] is True
    assert empty_prompt["summaryPresetName"] == "自定义提示词"
    assert empty_prompt["toggleActionLabel"] == "收起"


@pytest.mark.node
def test_mobile_dock_state_and_compact_balance_label() -> None:
    assert not _run_node_eval(
        'ui.computeMobileDockState({ activeTab: "batch", batchCount: 0 }).visible'
    )
    assert _run_node_eval(
        'ui.computeMobileDockState({ activeTab: "batch", batchCount: 2 }).visible'
    )
    assert not _run_node_eval(
        'ui.computeMobileDockState({ activeTab: "history", batchCount: 2 }).visible'
    )

    assert (
        _run_node_eval(
            'ui.formatCompactBalanceLabel({ configured: true, remaining_usd: 12.345, status: "ok", disabled: false })'
        )
        == "$12.35"
    )
    assert (
        _run_node_eval(
            'ui.formatCompactBalanceLabel({ configured: true, remaining_usd: 0.4, status: "disabled", disabled: true })'
        )
        == "$0.40"
    )
    assert (
        _run_node_eval("ui.formatCompactBalanceLabel({ configured: false })")
        == "未配置"
    )


class _IdOrderParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, str, dict[str, str | None]]] = []
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        self.tags.append((tag, attr_map))
        elem_id = attr_map.get("id")
        if elem_id is not None:
            self.elements.append((elem_id, tag, attr_map))


@pytest.fixture
def ui_client(
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> TestClient:
    return make_client(None)


def _fetch_index_html(client: TestClient, auth_headers: dict[str, str]) -> str:
    response = client.get("/", headers=auth_headers)
    assert response.status_code == 200
    return response.text


def _parse_index_html(
    client: TestClient, auth_headers: dict[str, str]
) -> tuple[str, _IdOrderParser]:
    html = _fetch_index_html(client, auth_headers)
    parser = _IdOrderParser()
    parser.feed(html)
    return html, parser


def test_static_ui_logic_is_served(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = ui_client.get("/static/ui_logic.js", headers=auth_headers)
    assert response.status_code == 200
    assert "computeToolbarState" in response.text
    overlay_response = ui_client.get("/static/overlay_stack.js", headers=auth_headers)
    assert overlay_response.status_code == 200
    assert "createOverlayStack" in overlay_response.text


def test_svg_favicon_is_linked_and_served(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, parser = _parse_index_html(ui_client, auth_headers)
    icon_links = [
        attrs
        for tag, attrs in parser.tags
        if tag == "link" and attrs.get("rel") == "icon"
    ]
    assert icon_links == [
        {"rel": "icon", "type": "image/svg+xml", "href": "/static/favicon.svg"}
    ]
    brand_icons = [
        attrs
        for tag, attrs in parser.tags
        if tag == "img" and "brand-icon" in (attrs.get("class") or "").split()
    ]
    assert len(brand_icons) == 1
    assert brand_icons[0].get("src") == "/static/favicon.svg"

    for path in ("/static/favicon.svg", "/favicon.ico"):
        response = ui_client.get(path, headers=auth_headers)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        assert "<svg" in response.text


def test_single_column_layout_without_permanent_sidebar(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, parser = _parse_index_html(ui_client, auth_headers)
    sidebar_asides = [
        attrs
        for tag, attrs in parser.tags
        if tag == "aside" and "sidebar" in (attrs.get("class") or "").split()
    ]
    assert sidebar_asides == []


def test_workspace_vertical_order_and_toolbar_button_sequence(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, parser = _parse_index_html(ui_client, auth_headers)
    ids = [elem_id for elem_id, _, _ in parser.elements]
    by_id = {elem_id: (tag, attrs) for elem_id, tag, attrs in parser.elements}

    for required_id in (
        "presetGrid",
        "promptInput",
        "promptModifiedBadge",
        "dropzone",
        "toolbar",
        "runBatchBtn",
        "retryFailedBtn",
        "exportSplitWrap",
        "batchExportBtn",
        "exportMenuBtn",
        "exportMenu",
        "zipExportMenuItem",
        "clearQueueBtn",
        "cardGrid",
        "historyZipBtn",
    ):
        assert required_id in by_id, f"Missing element #{required_id}"

    assert ids.index("presetGrid") < ids.index("promptInput")
    assert ids.index("promptInput") < ids.index("dropzone")
    assert ids.index("dropzone") < ids.index("toolbar")
    assert ids.index("toolbar") < ids.index("runBatchBtn")
    assert ids.index("runBatchBtn") < ids.index("retryFailedBtn")
    assert ids.index("retryFailedBtn") < ids.index("batchExportBtn")
    assert ids.index("batchExportBtn") < ids.index("exportMenuBtn")
    assert ids.index("exportMenuBtn") < ids.index("clearQueueBtn")
    assert ids.index("clearQueueBtn") < ids.index("cardGrid")
    assert "hidden" in by_id["exportMenuBtn"][1]
    assert "hidden" in by_id["exportMenu"][1]
    assert by_id["batchExportBtn"][1].get("onclick") == "triggerPrimaryExport()"
    assert by_id["zipExportMenuItem"][1].get("onclick") == "downloadAllZip()"
    assert by_id["historyZipBtn"][1].get("onclick") == "downloadHistoryZip()"
    assert "合并为单个压缩包，适合归档或转发" in html
    assert "保存到本地文件夹" not in html

    clear_classes = (by_id["clearQueueBtn"][1].get("class") or "").split()
    assert "btn-danger" not in clear_classes


def test_header_has_balance_hidden_gateway_and_advanced_drawer_controls(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, parser = _parse_index_html(ui_client, auth_headers)
    by_id = {elem_id: (tag, attrs) for elem_id, tag, attrs in parser.elements}

    assert "balanceStatus" in by_id
    assert "gatewayStatus" in by_id
    gateway_attrs = by_id["gatewayStatus"][1]
    style_value = (gateway_attrs.get("style") or "").replace(" ", "")
    assert "hidden" in gateway_attrs or "display:none" in style_value, (
        "gatewayStatus should be hidden by default until an error occurs"
    )

    for required_id in (
        "advancedSettingsBtn",
        "advancedDirtyDot",
        "advancedDrawer",
        "modelSelect",
        "qualitySelect",
        "concurrencySelect",
        "exportSizeSelect",
        "exportFormatSelect",
        "saveGlobalDefaultsBtn",
        "revertGlobalDefaultsBtn",
        "resetFactoryDefaultsBtn",
    ):
        assert required_id in by_id, f"Missing element #{required_id}"

    for removed_id in (
        "optAutoCrop",
        "optMaxEdge",
        "optEnhanceSmall",
        "modalCropNote",
    ):
        assert removed_id not in by_id, f"Removed element #{removed_id} still present"

    studio_js = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    assert "ADVANCED_STORAGE_KEY" not in studio_js
    assert "auto_crop_screenshot" not in studio_js
    assert "max_input_edge" not in studio_js
    assert "enhance_small" not in studio_js


def test_removes_developer_noise_and_keeps_sticky_toolbar_css(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html = _fetch_index_html(ui_client, auth_headers)
    assert "Cloudflare AI Gateway" not in html
    assert "CF 网关已就绪" not in html
    assert "累计 Tokens" not in html
    assert "预处理：" not in html
    assert "position: sticky;" in html
    assert re.search(r"\.toolbar[\s\S]*?position:\s*sticky", html)


def test_progressive_prompt_disclosure_and_responsive_shell_markup(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, parser = _parse_index_html(ui_client, auth_headers)
    by_id = {elem_id: (tag, attrs) for elem_id, tag, attrs in parser.elements}

    viewport_metas = [
        attrs.get("content") or ""
        for tag, attrs in parser.tags
        if tag == "meta" and attrs.get("name") == "viewport"
    ]
    assert any("viewport-fit=cover" in content for content in viewport_metas)

    assert "promptDisclosure" in by_id
    assert "promptDisclosureToggle" in by_id
    assert "promptEditorBody" in by_id
    assert "promptSummaryPreset" in by_id
    assert "hidden" in by_id["promptEditorBody"][1]
    assert by_id["promptDisclosureToggle"][1].get("aria-expanded") == "false"

    assert "mobileActionDock" in by_id
    assert "mobileRunBatchBtn" in by_id
    assert "mobileBatchExportBtn" in by_id
    assert "hidden" in by_id["mobileActionDock"][1]

    assert "balanceBackdrop" in by_id
    assert "closeBalanceSheetBtn" in by_id
    assert "balanceStatusCompact" in by_id

    assert "modalNavGroup" in by_id
    ids = [elem_id for elem_id, _, _ in parser.elements]
    assert ids.index("sliderStage") < ids.index("modalPrevBtn")
    assert ids.index("modalPrevBtn") < ids.index("modalNextBtn")
    assert ids.index("modalNextBtn") < ids.index("modalDownloadLink")
    assert "场景预设" in html


def test_responsive_css_and_js_ergonomics(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    css = (STATIC_DIR / "studio.css").read_text(encoding="utf-8")
    studio_js = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")

    assert "100dvh" in css
    assert "85dvh" in css
    assert "safe-area-inset-bottom" in css
    assert "safe-area-inset-left" in css
    assert "safe-area-inset-right" in css
    assert "font-size: 16px" in css
    assert 'input[type="text"],\n  .prompt-editor-shell textarea' in css
    assert "body.overlay-open" in css
    assert "html.overlay-open" in css
    assert ".mobile-action-dock" in css
    assert "z-index: 25;" in css
    assert "#historyGrid" in css
    assert "repeat(2, minmax(0, 1fr))" in css
    assert "scroll-snap-type: x proximity" in css

    assert "ResizeObserver" in studio_js
    assert "setPromptEditorOpen" in studio_js
    assert "syncOverlayScrollLock" in studio_js
    assert "mobileActionDock" in studio_js
    assert "promptDisclosureToggle" in studio_js
    assert "!isMobileViewport()" in studio_js


def test_user_facing_static_copy_avoids_deprecated_glossary_synonyms() -> None:
    for filename in ("index.html", "studio.js", "ui_logic.js", "overlay_stack.js"):
        content = (STATIC_DIR / filename).read_text(encoding="utf-8")
        assert "模板" not in content, (
            f"{filename} should use '场景预设' (Scene Preset) instead of '模板'"
        )


@pytest.mark.node
def test_inline_script_has_valid_javascript_syntax(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html = _fetch_index_html(ui_client, auth_headers)
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html)
    assert len(scripts) >= 1
    for idx, script_body in enumerate(scripts):
        completed = subprocess.run(
            ["node", "--check"],
            input=script_body,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, (
            f"Inline script #{idx} syntax error: {completed.stderr}"
        )


@pytest.mark.node
def test_static_javascript_files_have_valid_syntax() -> None:
    for filename in ("ui_logic.js", "overlay_stack.js", "studio.js"):
        script_path = STATIC_DIR / filename
        completed = subprocess.run(
            ["node", "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, f"{filename} syntax error: {completed.stderr}"


@pytest.mark.node
def test_source_image_file_validation_and_heic_preview_detection() -> None:
    cases = [
        ({"name": "photo.jpg", "type": "image/jpeg"}, True, False),
        ({"name": "photo.png", "type": "image/png"}, True, False),
        ({"name": "photo.webp", "type": "image/webp"}, True, False),
        ({"name": "IMG_001.HEIC", "type": ""}, True, True),
        ({"name": "IMG_002.heic", "type": "image/heic"}, True, True),
        ({"name": "IMG_003.HEIF", "type": "image/heif"}, True, True),
        ({"name": "IMG_004.heif", "type": "application/octet-stream"}, True, True),
        ({"name": "IMG_005.bin", "type": "image/heic-sequence"}, True, False),
        ({"name": "paste_blob", "type": "image/heic"}, True, True),
        ({"name": "notes.pdf", "type": "application/pdf"}, False, False),
        ({"name": "readme.txt", "type": ""}, False, False),
        ({"name": "photo.heic.txt", "type": "text/plain"}, False, False),
    ]
    for file_meta, expected_supported, expected_server_preview in cases:
        actual_supported = _run_node_eval(
            f"ui.isSupportedSourceImageFile({json.dumps(file_meta)})"
        )
        actual_server_preview = _run_node_eval(
            f"ui.needsServerPreview({json.dumps(file_meta)})"
        )
        assert actual_supported is expected_supported, file_meta
        assert actual_server_preview is expected_server_preview, file_meta

    assert (
        _run_node_eval(
            'ui.hasReadySourcePreview({ previewStatus: "ready", previewUrl: "blob:ok" })'
        )
        is True
    )
    assert (
        _run_node_eval(
            'ui.hasReadySourcePreview({ previewStatus: "loading", previewUrl: "blob:ok" })'
        )
        is False
    )
    assert (
        _run_node_eval(
            'ui.hasReadySourcePreview({ previewStatus: "ready", previewUrl: "" })'
        )
        is False
    )


def test_file_input_accept_and_copy_include_heic(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, parser = _parse_index_html(ui_client, auth_headers)
    by_id = {elem_id: (tag, attrs) for elem_id, tag, attrs in parser.elements}
    accept = by_id["fileInput"][1].get("accept") or ""
    assert "image/*" in accept
    assert ".heic" in accept
    assert ".heif" in accept
    assert "HEIC" in html


def test_builtin_scene_preset_is_single_and_covers_cutouts_and_conditional_framing(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    resp = ui_client.get("/api/config", headers=auth_headers)
    assert resp.status_code == 200
    presets = resp.json()["presets"]
    assert len(presets) == 1
    preset = presets[0]
    assert preset["id"] == "aliexpress_white"
    assert preset["name"] == "速卖通白底主图"
    assert "完整居中" in preset["tag"]
    assert "裁切不补全" in preset["tag"]
    assert "镂空" in preset["description"]
    prompt = preset["prompt"].lower()

    assert "isolate" in prompt
    assert "interior holes" in prompt
    assert "cutouts" in prompt
    assert "app ui overlays" in prompt
    assert "locally covered surface" in prompt
    assert "75–80%" in prompt
    assert "contact shadow" in prompt
    assert "never outpaint" in prompt
    assert "extra drop shadow" in prompt
    assert "pad outside" not in prompt
    assert "partial symbols" in prompt
    assert "on-device screens" in prompt
    assert "authenticity takes priority over sharpness" in prompt
    assert "ambient casts" in prompt


def test_index_initial_prompt_summary_matches_builtin_scene_preset(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, _ = _parse_index_html(ui_client, auth_headers)
    assert (
        '<span class="prompt-summary-preset" id="promptSummaryPreset">速卖通白底主图</span>'
        in html
    )
    assert "速卖通白底主图（推荐）" not in html


@pytest.mark.node
def test_format_export_size_label_maps_native_to_source_aspect_copy() -> None:
    assert _run_node_eval('ui.formatExportSizeLabel("native")') == "原图比例"
    assert _run_node_eval('ui.formatExportSizeLabel("1000x1000")') == "1000x1000"
    assert _run_node_eval('ui.formatExportSizeLabel("800x800")') == "800x800"


def test_frontend_uses_auto_upstream_size_and_native_source_aspect_copy(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, _ = _parse_index_html(ui_client, auth_headers)
    assert '<option value="native">原图比例（模型原生）</option>' in html
    assert "1024×1024（模型原生）" not in html

    studio_js = ui_client.get("/static/studio.js", headers=auth_headers).text
    assert 'formData.append("size", "auto")' in studio_js
    assert 'formData.append("size", "1024x1024")' not in studio_js
    assert "UI.formatExportSizeLabel(" in studio_js


def test_quality_select_markup_has_neutral_labels_without_hardcoded_prices(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, _ = _parse_index_html(ui_client, auth_headers)
    assert '<option value="low">low（快速省钱）</option>' in html
    assert '<option value="medium" selected>medium（主力推荐）</option>' in html
    assert '<option value="high">high（最高细节）</option>' in html
    assert "$0.015" not in html
    assert "$0.04" not in html
    assert "$0.12" not in html

    ui_logic_js = ui_client.get("/static/ui_logic.js", headers=auth_headers).text
    assert "MODEL_UNIT_ESTIMATE_USD" not in ui_logic_js
    assert "0.015" not in ui_logic_js
    assert "0.035" not in ui_logic_js
