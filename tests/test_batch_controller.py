from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from product_studio.app import STATIC_DIR

BATCH_CONTROLLER_PATH = STATIC_DIR / "batch_controller.js"


def _run_node(script_body: str) -> Any:
    wrapper = f"""
const bc = require({json.dumps(str(BATCH_CONTROLLER_PATH))});
(async () => {{
  const result = await (async () => {{
{script_body}
  }})();
  process.stdout.write(JSON.stringify(result === undefined ? null : result));
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}});
"""
    completed = subprocess.run(
        ["node", "-e", wrapper],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"Node test failed (code {completed.returncode}): {completed.stderr}"
        )
    return json.loads(completed.stdout)


@pytest.mark.node
def test_batch_refinement_branches_from_the_selected_revision() -> None:
    result = _run_node(
        """
        const root = { id: "root", root_id: "root", parent_id: null };
        const requests = [];
        let generations = 0;
        const controller = bc.createBatchController({ adapters: {
          createObjectUrl: () => "blob:source",
          generateImage: async () => ({
            ok: true,
            data: ++generations === 1 ? root : { id: "new-root", root_id: "new-root" },
          }),
          refineImage: async (request) => {
            requests.push(request);
            return { ok: true, data: {
              id: `edit-${requests.length}`, root_id: "root", parent_id: request.parent_id,
            } };
          },
        } });
        const { added: [{ uid }] } = controller.addFiles([{ name: "mug.png", type: "image/png" }]);
        const view = () => controller.getSnapshot().items[0];
        await controller.runItem(uid, { prompt: "White background" });
        const initial = view();
        await controller.runRefinement(view().result, { edit_instruction: "  Restore badge  " });
        const afterFirst = view();
        controller.selectRevision(uid, "root");
        const selected = view();
        await controller.runRefinement(view().result, {
          edit_instruction: "Keep the box", model: "gpt-image-2.6-sunburst", quality: "high",
        });
        const branched = view();
        await controller.runItem(uid, { prompt: "Fresh generation" });
        return { initial, afterFirst, selected, branched, requests, regenerated: view() };
        """
    )
    assert [revision["id"] for revision in result["initial"]["revisions"]] == ["root"]
    assert result["initial"]["activeRevisionId"] == "root"
    assert result["afterFirst"]["result"]["id"] == "edit-1"
    assert (
        result["selected"]["activeRevisionId"]
        == result["selected"]["result"]["id"]
        == "root"
    )
    assert [
        (rev["id"], rev["parent_id"]) for rev in result["branched"]["revisions"]
    ] == [
        ("root", None),
        ("edit-1", "root"),
        ("edit-2", "root"),
    ]
    assert (
        result["branched"]["activeRevisionId"]
        == result["branched"]["result"]["id"]
        == "edit-2"
    )
    assert result["requests"] == [
        {"parent_id": "root", "edit_instruction": "Restore badge"},
        {
            "parent_id": "root",
            "edit_instruction": "Keep the box",
            "model": "gpt-image-2.6-sunburst",
            "quality": "high",
        },
    ]
    assert result["regenerated"]["activeRevisionId"] == "new-root"
    assert [rev["id"] for rev in result["regenerated"]["revisions"]] == ["new-root"]


@pytest.mark.node
def test_refinement_guards_each_lineage_and_preserves_failed_drafts_for_retry() -> None:
    result = _run_node(
        """
        const requests = [];
        const finish = [];
        const balance = (request_count) => ({
          configured: true, key_fingerprint: "key", billing_month: "2026-12", request_count,
        });
        const controller = bc.createBatchController({ adapters: {
          createObjectUrl: () => "blob:source",
          generateImage: async ({ file }) => ({
            ok: true, data: { id: file.name, root_id: file.name },
          }),
          refineImage: (request) => new Promise((resolve) => {
            requests.push(request);
            finish.push(resolve);
          }),
        } });
        controller.addFiles([
          { name: "mug.png", type: "image/png" },
          { name: "box.png", type: "image/png" },
        ]);
        await controller.runBatch({ prompt: "White", rerunAll: true });
        const [mug, box] = controller.getSnapshot().items;
        const first = controller.runRefinement(mug.result, { edit_instruction: "Restore badge" });
        const duplicate = controller.runRefinement(
          { id: "another-parent", root_id: "mug.png" }, { edit_instruction: "Duplicate" },
        );
        const other = controller.runRefinement(box.result, { edit_instruction: "Restore edge" });
        const inFlight = controller.getRefinementState("mug.png");
        finish[1]({ ok: true, data: {
          id: "edited-box", root_id: "box.png", parent_id: "box.png", balance: balance(3),
        } });
        await other;
        finish[0]({ ok: false, status: 429, retryAfterSeconds: 10, data: { balance: balance(2) } });
        await first;
        const failure = controller.getRefinementState("mug.png");
        const activeAfterFailure = controller.getSnapshot().items.map((item) => item.activeRevisionId);
        const retry = controller.runRefinement(mug.result, { edit_instruction: failure.refineDraft });
        finish[2]({ ok: true, data: {
          id: "edited-mug", root_id: "mug.png", parent_id: "mug.png", balance: balance(4),
        } });
        await retry;
        return {
          duplicate: await duplicate, inFlight, failure, activeAfterFailure, requests,
          final: controller.getRefinementState("mug.png"),
          balance: controller.getSnapshot().balance.request_count,
        };
        """
    )
    assert result["duplicate"] == {"skipped": True, "reason": "refining"}
    assert result["inFlight"]["refining"]
    assert not result["failure"]["refining"]
    assert result["failure"]["refineDraft"] == "Restore badge"
    assert "10" in result["failure"]["refineError"]
    assert result["activeAfterFailure"] == ["mug.png", "edited-box"]
    assert result["requests"] == [
        {"parent_id": "mug.png", "edit_instruction": "Restore badge"},
        {"parent_id": "box.png", "edit_instruction": "Restore edge"},
        {"parent_id": "mug.png", "edit_instruction": "Restore badge"},
    ]
    assert result["final"] == {"refining": False, "refineDraft": "", "refineError": ""}
    assert result["balance"] == 4


@pytest.mark.node
def test_refinement_form_restores_failed_parent_and_overrides() -> None:
    result = _run_node(
        """
        const root = { id: "mug", model: "gpt-image-2.5-sunburst", quality: "medium" };
        const newest = {
          id: "edit", root_id: root.id, model: "gpt-image-2.6-sunburst", quality: "high",
        };
        const revisions = [root, newest];
        const controller = bc.createBatchController({ adapters: {
          refineImage: async () => ({ ok: false, status: 409, data: { detail: "Already refining" } }),
        } });
        const inherited = controller.getRefinementForm(root);
        const options = { edit_instruction: "Restore badge", model: newest.model, quality: "low" };
        await controller.runRefinement(root, options);
        return {
          inherited,
          reopened: controller.getRetryParentId(revisions, newest.id),
          failed: controller.getRefinementForm(root, options),
          edited: controller.getRefinementForm(root, { ...options, quality: "medium" }).retrying,
          explicitlyInherited: controller.getRefinementForm(root, {
            ...options, model: "", quality: "",
          }).parametersModified,
          switched: controller.getRefinementForm(newest),
        };
        """
    )
    assert result == {
        "inherited": {
            "edit_instruction": "",
            "model": "gpt-image-2.5-sunburst",
            "quality": "medium",
            "refining": False,
            "refineError": "",
            "retrying": False,
            "parametersModified": False,
        },
        "reopened": "mug",
        "failed": {
            "edit_instruction": "Restore badge",
            "model": "gpt-image-2.6-sunburst",
            "quality": "low",
            "refining": False,
            "refineError": "Already refining",
            "retrying": True,
            "parametersModified": True,
        },
        "edited": False,
        "explicitlyInherited": False,
        "switched": {
            "edit_instruction": "",
            "model": "gpt-image-2.6-sunburst",
            "quality": "high",
            "refining": False,
            "refineError": "",
            "retrying": False,
            "parametersModified": False,
        },
    }


@pytest.mark.node
def test_edit_instruction_length_warning_matches_textarea_length() -> None:
    result = _run_node(
        """
        return [
          "修".repeat(1799),
          " " + "修".repeat(1797) + "📦",
          "修".repeat(2000),
          "",
        ].map((editInstruction) =>
          bc.formatEditInstructionLengthWarning(editInstruction, 2000)
        );
        """
    )

    assert result == ["", "1800 / 2000", "2000 / 2000", ""]


@pytest.mark.node
def test_compare_prompt_state_separates_edit_instruction_from_full_upstream_prompt() -> (
    None
):
    result = _run_node(
        """
        return {
          initial: bc.computeComparePromptState({
            prompt: "Isolate the product on pure white.",
          }),
          refinement: bc.computeComparePromptState({
            edit_instruction: "恢复包装上的标签",
            prompt: "Image 1 ... Current Edit Instruction:\\n恢复包装上的标签",
          }),
          instructionOnly: bc.computeComparePromptState({
            edit_instruction: "恢复包装上的标签",
          }),
          empty: bc.computeComparePromptState({}),
        };
        """
    )

    assert result == {
        "initial": {
            "visible": True,
            "showEditInstruction": False,
            "editInstructionText": "",
            "showInitialPrompt": True,
            "showFullPromptDisclosure": False,
            "promptText": "Isolate the product on pure white.",
        },
        "refinement": {
            "visible": True,
            "showEditInstruction": True,
            "editInstructionText": "恢复包装上的标签",
            "showInitialPrompt": False,
            "showFullPromptDisclosure": True,
            "promptText": "Image 1 ... Current Edit Instruction:\n恢复包装上的标签",
        },
        "instructionOnly": {
            "visible": True,
            "showEditInstruction": True,
            "editInstructionText": "恢复包装上的标签",
            "showInitialPrompt": False,
            "showFullPromptDisclosure": False,
            "promptText": "",
        },
        "empty": {
            "visible": False,
            "showEditInstruction": False,
            "editInstructionText": "",
            "showInitialPrompt": False,
            "showFullPromptDisclosure": False,
            "promptText": "",
        },
    }


@pytest.mark.node
def test_exports_use_active_revisions_at_the_start_of_export() -> None:
    result = _run_node(
        """
        const downloads = [];
        const zips = [];
        const written = {};
        let openFolder;
        const product = (id, root_id, name) => ({
          id, root_id, url: `/images/${id}`, filename: `${id}_${name}_white.png`,
          export_filename: `${name}_white.png`,
        });
        const controller = bc.createBatchController({ adapters: {
          createObjectUrl: () => "blob:source",
          generateImage: async ({ file }) => ({
            ok: true, data: product(file.name, file.name, file.name),
          }),
          refineImage: async () => ({ ok: true, data: product("mug-edit", "mug", "mug") }),
          downloadSingle: (...args) => downloads.push(args),
          exportZip: (filenames) => zips.push(filenames),
          supportsFolderExport: () => true,
          fetchExportBlob: (item) => item.result.url,
          pickDirectory: () => new Promise((resolve) => { openFolder = resolve; }),
        } });
        const { added: [mug] } = controller.addFiles([{ name: "mug", type: "image/png" }]);
        await controller.runBatch({ prompt: "White" });
        await controller.runRefinement(controller.getCompletedItems()[0].result, {
          edit_instruction: "Restore badge",
        });
        await controller.exportPrimary();
        controller.addFiles([{ name: "box", type: "image/png" }]);
        await controller.runBatch({ prompt: "White" });
        await controller.exportToZip();
        const saving = controller.exportToFolder();
        controller.selectRevision(mug.uid, "mug");
        openFolder({
          async getFileHandle(name) {
            return { async createWritable() {
              return { write: (bytes) => { written[name] = bytes; }, async close() {} };
            } };
          },
        });
        await saving;
        await controller.exportToZip();
        return { downloads, zips, written };
        """
    )
    assert result["downloads"] == [["/images/mug-edit", "mug_white.png"]]
    assert result["zips"] == [
        ["mug-edit_mug_white.png", "box_box_white.png"],
        ["mug_mug_white.png", "box_box_white.png"],
    ]
    assert result["written"] == {
        "mug_white.png": "/images/mug-edit",
        "box_white.png": "/images/box",
    }


@pytest.mark.node
def test_history_refinement_syncs_matching_batch_lineage_and_isolates_exports() -> None:
    result = _run_node(
        """
        const product = (id, root_id, parent_id, created_at) => ({
          id, root_id, parent_id, created_at, filename: `${id}.png`,
        });
        const root = product("mug", "mug", null, 1);
        const historyEdit = product("mug-history-edit", "mug", "mug", 2);
        const other = product("box", "box", null, 3);
        const historyOnly = product("lamp", "lamp", null, 4);
        const zips = [];
        const controller = bc.createBatchController({ adapters: {
          createObjectUrl: () => "blob:source",
          generateImage: async ({ file }) => ({
            ok: true, data: file.name === "mug.png" ? root : other,
          }),
          refineImage: async ({ parent_id }) => ({
            ok: true, data: parent_id === historyEdit.id
              ? product("mug-new", "mug", historyEdit.id, 5)
              : product("lamp-new", "lamp", historyOnly.id, 6),
          }),
          exportZip: (filenames) => zips.push(filenames),
        } });
        controller.addFiles([
          { name: "mug.png", type: "image/png" },
          { name: "box.png", type: "image/png" },
        ]);
        await controller.runBatch({ prompt: "White" });
        await controller.runRefinement(historyEdit, {
          edit_instruction: "Restore badge", historyRevisions: [root, historyEdit],
        });
        await controller.runRefinement(historyOnly, {
          edit_instruction: "Restore shadow", historyRevisions: [historyOnly],
        });
        await controller.exportToZip();
        const items = controller.getSnapshot().items;
        const selected = controller.selectRevision(items[0].uid, historyEdit.id);
        const intervening = product("mug-external", "mug", historyEdit.id, 4);
        const latest = items[0].result;
        controller.syncHistoryLineages([
          { ...latest, revisions: [root, historyEdit, intervening, latest] },
          { ...historyOnly, revisions: [historyOnly] },
        ]);
        await controller.exportToZip();
        const describeItems = (entries) => entries.map(({ activeRevisionId, revisions }) => ({
          activeRevisionId, revisions: revisions.map(({ id }) => id),
        }));
        return {
          zips, selected, items: describeItems(items),
          refreshed: describeItems(controller.getSnapshot().items),
        };
        """
    )
    assert result == {
        "zips": [
            ["mug-new.png", "box.png"],
            ["mug-history-edit.png", "box.png"],
        ],
        "selected": True,
        "items": [
            {
                "activeRevisionId": "mug-new",
                "revisions": ["mug", "mug-history-edit", "mug-new"],
            },
            {"activeRevisionId": "box", "revisions": ["box"]},
        ],
        "refreshed": [
            {
                "activeRevisionId": "mug-history-edit",
                "revisions": ["mug", "mug-history-edit", "mug-external", "mug-new"],
            },
            {"activeRevisionId": "box", "revisions": ["box"]},
        ],
    }


@pytest.mark.node
def test_pure_toolbar_prompt_dock_drawer_and_cost_derivations() -> None:
    result = _run_node(
        """
        const models = [
          {
            id: "gpt-image-2.5-sunburst",
            label: "gpt-image-2.5-sunburst（默认推荐）",
            unit_estimates_usd: { low: 0.015, medium: 0.04, high: 0.12 },
          },
          {
            id: "gpt-image-2.6-sunburst",
            label: "gpt-image-2.6-sunburst（精细编辑）",
            unit_estimates_usd: { low: 0.035, medium: 0.07, high: 0.12 },
          },
        ];
        const factory = {
          model: "gpt-image-2.5-sunburst",
          quality: "medium",
          concurrency: 2,
          exportSize: "1000x1000",
          exportFormat: "png",
        };
        const globalDefaults = { ...factory, quality: "high", concurrency: 3 };
        const sessionEdit = { ...globalDefaults, exportFormat: "webp" };

        return {
          pendingToolbar: bc.computeToolbarState({
            total: 3, doneCount: 1, pendingCount: 2, runningCount: 0, errorCount: 0,
            isBatchRunning: false, stopRequested: false, generationDisabled: false,
            apiConfigured: true, supportsFolderExport: false, isExporting: false,
          }),
          allDoneFolderToolbar: bc.computeToolbarState({
            total: 4, doneCount: 4, pendingCount: 0, runningCount: 0, errorCount: 0,
            isBatchRunning: false, stopRequested: false, generationDisabled: false,
            apiConfigured: true, supportsFolderExport: true, isExporting: false,
          }),
          runningToolbar: bc.computeToolbarState({
            total: 5, doneCount: 2, pendingCount: 2, runningCount: 1, errorCount: 0,
            isBatchRunning: true, stopRequested: false, generationDisabled: false,
            apiConfigured: true, supportsFolderExport: true, isExporting: false,
          }),
          stoppingToolbar: bc.computeToolbarState({
            total: 5, doneCount: 2, pendingCount: 2, runningCount: 1, errorCount: 0,
            isBatchRunning: true, stopRequested: true, generationDisabled: false,
            apiConfigured: true, supportsFolderExport: true, isExporting: false,
          }),
          singleRunningToolbar: bc.computeToolbarState({
            total: 2, doneCount: 1, pendingCount: 0, runningCount: 1, errorCount: 0,
            isBatchRunning: false, stopRequested: false, generationDisabled: false,
            apiConfigured: true,
          }),
          disabledToolbar: bc.computeToolbarState({
            total: 3, doneCount: 2, pendingCount: 1, runningCount: 0, errorCount: 0,
            isBatchRunning: false, stopRequested: false, generationDisabled: true,
            apiConfigured: true,
          }),
          promptClean: bc.computePromptDisclosureState({
            isOpen: false,
            currentText: "Pure white background",
            presetPrompt: "Pure white background",
            presetName: "速卖通白底主图",
          }),
          promptDirty: bc.computePromptDisclosureState({
            isOpen: true,
            currentText: "  Pure white with shadow  ",
            presetPrompt: "Pure white background",
            presetName: "",
          }),
          dockEmpty: bc.computeMobileDockState({ activeTab: "batch", batchCount: 0 }),
          dockBatch: bc.computeMobileDockState({ activeTab: "batch", batchCount: 2 }),
          dockHistory: bc.computeMobileDockState({ activeTab: "history", batchCount: 2 }),
          compactOk: bc.formatCompactBalanceLabel({ configured: true, remaining_usd: 12.345 }),
          compactUnconfigured: bc.formatCompactBalanceLabel({ configured: false }),
          drawerSynced: bc.computeAdvancedDrawerState(globalDefaults, globalDefaults, factory),
          drawerDirty: bc.computeAdvancedDrawerState(sessionEdit, globalDefaults, factory),
          drawerSaving: bc.computeAdvancedDrawerState(sessionEdit, globalDefaults, factory, { isSaving: true }),
          drawerBeforeLoad: bc.computeAdvancedDrawerState(sessionEdit, factory, factory, { isConfigLoaded: false }),
          neutralEstimate: bc.estimateUnitCostUsd("gpt-image-2.5-sunburst", "medium", []),
          neutralLabel: bc.formatQualityOptionLabel("gpt-image-2.5-sunburst", "medium", []),
          pricedBatch25: bc.estimateBatchCostUsd(5, "gpt-image-2.5-sunburst", "medium", models),
          pricedBatch26: bc.estimateBatchCostUsd(4, "gpt-image-2.6-sunburst", "low", models),
          pricedLabel26: bc.formatQualityOptionLabel("gpt-image-2.6-sunburst", "low", models),
          nativeLabel: bc.formatExportSizeLabel("native"),
          squareLabel: bc.formatExportSizeLabel("1000x1000"),
          resultSummary: bc.formatResultSummary({
            output_size: "1000x1000",
            size_kb: 245.6,
            elapsed: 8.4,
            cost_usd: 0.042,
          }),
          confirmClearNoDone: bc.shouldConfirmClearBatch([{ status: "pending" }, { status: "error" }]),
          confirmClearWithDone: bc.shouldConfirmClearBatch([{ status: "pending" }, { status: "done" }]),
        };
        """
    )

    assert result["pendingToolbar"]["runButton"] == {
        "variant": "primary",
        "disabled": False,
        "label": "开始批量生成 (2 张待处理)",
    }
    assert result["allDoneFolderToolbar"]["runButton"]["label"] == "重新生成全部 (4 张)"
    assert result["allDoneFolderToolbar"]["exportButton"] == {
        "variant": "primary",
        "disabled": False,
        "mode": "folder",
        "label": "保存到文件夹 (4 张)",
    }
    assert result["allDoneFolderToolbar"]["exportSplitVisible"] is True
    assert result["runningToolbar"]["runButton"]["label"] == "停止剩余任务 (2/5)"
    assert result["stoppingToolbar"]["runButton"]["label"] == "正在停止..."
    assert result["singleRunningToolbar"]["runButton"]["label"] == "生成中... (1 张)"
    assert result["singleRunningToolbar"]["runButton"]["disabled"] is True
    assert result["disabledToolbar"]["runButton"]["disabled"] is True
    assert result["disabledToolbar"]["exportButton"]["variant"] == "primary"
    assert result["promptClean"] == {
        "isModified": False,
        "summaryPresetName": "速卖通白底主图",
        "toggleActionLabel": "展开",
    }
    assert result["promptDirty"] == {
        "isModified": True,
        "summaryPresetName": "自定义提示词",
        "toggleActionLabel": "收起",
    }
    assert result["dockEmpty"] == {"visible": False}
    assert result["dockBatch"] == {"visible": True}
    assert result["dockHistory"] == {"visible": False}
    assert result["compactOk"] == "$12.35"
    assert result["compactUnconfigured"] == "未配置"
    assert result["drawerSynced"] == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": True,
    }
    assert result["drawerDirty"]["canSaveGlobalDefaults"] is True
    assert result["drawerSaving"]["canSaveGlobalDefaults"] is False
    assert result["drawerSaving"]["canRevertToGlobal"] is True
    assert result["drawerBeforeLoad"] == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": False,
    }
    assert result["neutralEstimate"] is None
    assert result["neutralLabel"] == "medium（主力推荐）"
    assert result["pricedBatch25"] == pytest.approx(0.2, abs=1e-3)
    assert result["pricedBatch26"] == pytest.approx(0.14, abs=1e-3)
    assert result["pricedLabel26"] == "low（快速省钱 · 约 $0.035/张）"
    assert result["nativeLabel"] == "原图比例"
    assert result["squareLabel"] == "1000x1000"
    assert result["resultSummary"] == "1000x1000 · 245.6 KB · 耗时 8.4s · 约 $0.042"
    assert result["confirmClearNoDone"] is False
    assert result["confirmClearWithDone"] is True


@pytest.mark.node
def test_friendly_errors_heif_detection_export_names_and_stale_balance_guard() -> None:
    result = _run_node(
        """
        const currentBalance = {
          configured: true,
          key_fingerprint: "fp_abc",
          billing_month: "2026-11",
          request_count: 5,
          used_usd: 0.42,
        };
        return {
          err401: bc.formatFriendlyError("Unauthorized", 401),
          err402: bc.formatFriendlyError("余额触及阈值", 402),
          err429Wait: bc.formatFriendlyError("rate limit", 429, { retryAfterSeconds: 12 }),
          err429Now: bc.formatFriendlyError("rate limit", 429, { retryAfterSeconds: 0 }),
          err429Quota: bc.formatFriendlyError("Limit 1401 reached", 429, { errorCode: "INSUFFICIENT_QUOTA" }),
          err429Queue: bc.formatFriendlyError("上游排队等待超时，请约 15 秒后重试", 429, {
            errorCode: "UPSTREAM_QUEUE_TIMEOUT",
            retryAfterSeconds: 15,
          }),
          err504: bc.formatFriendlyError("timeout", 504),
          heicSupported: bc.isSupportedSourceImageFile({ name: "IMG_001.HEIC", type: "" }),
          heicNeedsPreview: bc.needsServerPreview({ name: "IMG_001.HEIC", type: "" }),
          pngNeedsPreview: bc.needsServerPreview({ name: "photo.png", type: "image/png" }),
          pdfSupported: bc.isSupportedSourceImageFile({ name: "notes.pdf", type: "application/pdf" }),
          readyPreview: bc.hasReadySourcePreview({ previewStatus: "ready", previewUrl: "blob:1" }),
          loadingPreview: bc.hasReadySourcePreview({ previewStatus: "loading", previewUrl: "blob:1" }),
          derivedName: bc.deriveExportFilename("a1b2c3d4e5f6_SKU_1_white.png"),
          planned: bc.planBatchExportNames(
            [
              { id: 1, result: { filename: "aaaaaaaaaaaa_mug_white.png" } },
              { id: 2, result: { filename: "bbbbbbbbbbbb_MUG_white.png" } },
              { id: 3, result: { filename: "cccccccccccc_cup_white.jpg" } },
            ],
            ["mug_white.png", "mug_white_2.png"]
          ).map((entry) => ({ id: entry.item.id, exportName: entry.exportName })),
          staleLowerCount: bc.isStaleBalanceSnapshot(currentBalance, {
            ...currentBalance, request_count: 4, used_usd: 0.50,
          }),
          staleLowerSpendSameCount: bc.isStaleBalanceSnapshot(currentBalance, {
            ...currentBalance, request_count: 5, used_usd: 0.30,
          }),
          freshHigherCount: bc.isStaleBalanceSnapshot(currentBalance, {
            ...currentBalance, request_count: 6, used_usd: 0.46,
          }),
          freshNewMonth: bc.isStaleBalanceSnapshot(currentBalance, {
            ...currentBalance, billing_month: "2026-12", request_count: 0, used_usd: 0,
          }),
        };
        """
    )

    assert "401" in result["err401"]
    assert result["err402"] == "余额触及阈值"
    assert "12 秒" in result["err429Wait"]
    assert "立即重试失败项" in result["err429Now"]
    assert "额度" in result["err429Quota"]
    assert "鉴权" not in result["err429Quota"]
    assert "15 秒" in result["err429Queue"]
    assert "504" in result["err504"]
    assert result["heicSupported"] is True
    assert result["heicNeedsPreview"] is True
    assert result["pngNeedsPreview"] is False
    assert result["pdfSupported"] is False
    assert result["readyPreview"] is True
    assert result["loadingPreview"] is False
    assert result["derivedName"] == "SKU_1_white.png"
    assert result["planned"] == [
        {"id": 1, "exportName": "mug_white_3.png"},
        {"id": 2, "exportName": "MUG_white_4.png"},
        {"id": 3, "exportName": "cup_white.jpg"},
    ]
    assert result["staleLowerCount"] is True
    assert result["staleLowerSpendSameCount"] is True
    assert result["freshHigherCount"] is False
    assert result["freshNewMonth"] is False


@pytest.mark.node
def test_controller_config_and_global_defaults_validation_lifecycle() -> None:
    result = _run_node(
        """
        const savedPayloads = [];
        let shouldFailConfig = false;
        const configPayload = {
          api_configured: true,
          presets: [
            { id: "aliexpress_white", name: "速卖通白底主图", prompt: "Pure white" },
          ],
          models: [
            {
              id: "gpt-image-2.5-sunburst",
              label: "gpt-image-2.5-sunburst",
              unit_estimates_usd: { low: 0.015, medium: 0.04, high: 0.12 },
            },
            {
              id: "gpt-image-2.6-sunburst",
              label: "gpt-image-2.6-sunburst",
              unit_estimates_usd: { low: 0.035, medium: 0.07, high: 0.12 },
            },
          ],
          factory_defaults: {
            model: "gpt-image-2.5-sunburst",
            quality: "medium",
            concurrency: 2,
            export_size: "1000x1000",
            export_format: "png",
          },
          global_defaults: {
            model: "gpt-image-2.6-sunburst",
            quality: "high",
            concurrency: 3,
            export_size: "800x800",
            export_format: "webp",
          },
          balance: {
            configured: true,
            status: "ok",
            disabled: false,
            billing_month: "2026-11",
            remaining_usd: 20.0,
            used_usd: 5.0,
            request_count: 2,
          },
        };

        const controller = bc.createBatchController({
          adapters: {
            async fetchConfig() {
              if (shouldFailConfig) throw new Error("offline");
              return configPayload;
            },
            async saveGlobalDefaults(payload) {
              savedPayloads.push(payload);
              return { global_defaults: payload };
            },
          },
        });

        const beforeLoad = controller.getSnapshot();

        controller.updateSettings({
          model: "",
          quality: "ultra",
          concurrency: "not-a-number",
          exportSize: "999x999",
          exportFormat: "bmp",
        });
        const invalidBeforeLoad = controller.getSettings();

        const loadOk = await controller.loadConfig();
        const afterLoad = controller.getSnapshot();

        controller.updateSettings({
          model: "retired-model",
          quality: "bogus",
          concurrency: 99,
          exportSize: "",
          exportFormat: "gif",
        });
        const afterInvalidUpdate = controller.getSettings();

        controller.updateSettings({
          model: "gpt-image-2.5-sunburst",
          quality: "low",
          concurrency: 4,
          exportSize: "native",
          exportFormat: "jpg",
        });
        const afterSessionOverride = controller.getSnapshot();

        controller.revertToGlobalDefaults();
        const afterRevert = controller.getSnapshot();

        controller.resetToFactoryDefaults();
        const afterReset = controller.getSnapshot();

        const saveResult = await controller.saveGlobalDefaults();
        const afterSave = controller.getSnapshot();

        shouldFailConfig = true;
        const failedLoad = await controller.loadConfig();
        const afterFailedLoad = controller.getSnapshot();

        return {
          beforeLoadLoaded: beforeLoad.isConfigLoaded,
          beforeLoadLabels: beforeLoad.qualityOptionLabels,
          invalidBeforeLoad,
          loadOk: loadOk.ok,
          afterLoadSettings: afterLoad.settings,
          afterLoadLabels: afterLoad.qualityOptionLabels,
          afterLoadDrawer: afterLoad.advancedDrawerState,
          afterInvalidUpdate,
          afterSessionOverrideSettings: afterSessionOverride.settings,
          afterSessionOverrideLabels: afterSessionOverride.qualityOptionLabels,
          afterSessionOverrideDrawer: afterSessionOverride.advancedDrawerState,
          afterSessionOverrideSummary: afterSessionOverride.paramSummaryText,
          afterRevertSettings: afterRevert.settings,
          afterResetSettings: afterReset.settings,
          afterResetDrawer: afterReset.advancedDrawerState,
          saveOk: saveResult.ok,
          savedPayloads,
          afterSaveDrawer: afterSave.advancedDrawerState,
          failedLoadOk: failedLoad.ok,
          afterFailedLoadLabels: afterFailedLoad.qualityOptionLabels,
        };
        """
    )

    assert result["beforeLoadLoaded"] is False
    assert result["beforeLoadLabels"] == {
        "low": "low（快速省钱）",
        "medium": "medium（主力推荐）",
        "high": "high（最高细节）",
    }
    assert result["invalidBeforeLoad"] == {
        "model": "gpt-image-2.5-sunburst",
        "quality": "medium",
        "concurrency": 2,
        "exportSize": "1000x1000",
        "exportFormat": "png",
    }
    assert result["loadOk"] is True
    assert result["afterLoadSettings"] == {
        "model": "gpt-image-2.6-sunburst",
        "quality": "high",
        "concurrency": 3,
        "exportSize": "800x800",
        "exportFormat": "webp",
    }
    assert result["afterLoadLabels"] == {
        "low": "low（快速省钱 · 约 $0.035/张）",
        "medium": "medium（主力推荐 · 约 $0.07/张）",
        "high": "high（最高细节 · 约 $0.12/张）",
    }
    assert result["afterLoadDrawer"] == {
        "hasUnsavedChanges": False,
        "canSaveGlobalDefaults": False,
        "canRevertToGlobal": False,
        "canResetToFactory": True,
    }
    assert result["afterInvalidUpdate"] == result["afterLoadSettings"]
    assert result["afterSessionOverrideSettings"] == {
        "model": "gpt-image-2.5-sunburst",
        "quality": "low",
        "concurrency": 4,
        "exportSize": "native",
        "exportFormat": "jpg",
    }
    assert (
        result["afterSessionOverrideLabels"]["low"] == "low（快速省钱 · 约 $0.015/张）"
    )
    assert result["afterSessionOverrideDrawer"]["canSaveGlobalDefaults"] is True
    assert result["afterSessionOverrideSummary"] == "low · 原图比例 JPG · 4路并发"
    assert result["afterRevertSettings"] == result["afterLoadSettings"]
    assert result["afterResetSettings"]["model"] == "gpt-image-2.5-sunburst"
    assert result["afterResetDrawer"]["canSaveGlobalDefaults"] is True
    assert result["afterResetDrawer"]["canResetToFactory"] is False
    assert result["saveOk"] is True
    assert result["savedPayloads"] == [
        {
            "model": "gpt-image-2.5-sunburst",
            "quality": "medium",
            "concurrency": 2,
            "export_size": "1000x1000",
            "export_format": "png",
        }
    ]
    assert result["afterSaveDrawer"]["hasUnsavedChanges"] is False
    assert result["failedLoadOk"] is False
    assert result["afterFailedLoadLabels"] == {
        "low": "low（快速省钱）",
        "medium": "medium（主力推荐）",
        "high": "high（最高细节）",
    }


@pytest.mark.node
def test_controller_batch_concurrency_uses_validated_settings_and_stops_on_402_or_disabled_balance() -> (
    None
):
    result = _run_node(
        """
        let inFlight = 0;
        let maxInFlight = 0;
        const sentRequests = [];
        let balanceRefreshes = 0;

        const controller = bc.createBatchController({
          adapters: {
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file, prompt, settings }) {
              sentRequests.push({ name: file.name, prompt, settings: { ...settings } });
              inFlight += 1;
              if (inFlight > maxInFlight) maxInFlight = inFlight;
              await new Promise((resolve) => setTimeout(resolve, 15));
              inFlight -= 1;
              return {
                ok: true,
                status: 200,
                data: {
                  filename: "aaaaaaaaaaaa_" + file.name,
                  export_filename: file.name,
                  url: "/api/download/aaaaaaaaaaaa_" + file.name,
                  created_at: 100,
                  output_size: "1000x1000",
                  size_kb: 42.1,
                  elapsed: 1.2,
                  cost_usd: 0.04,
                  balance: {
                    configured: true,
                    key_fingerprint: "fp1",
                    billing_month: "2026-11",
                    request_count: sentRequests.length,
                    used_usd: sentRequests.length * 0.04,
                    remaining_usd: 20 - sentRequests.length * 0.04,
                    disabled: false,
                    status: "ok",
                  },
                },
              };
            },
            async refreshBalance() {
              balanceRefreshes += 1;
              return {
                configured: true,
                key_fingerprint: "fp1",
                billing_month: "2026-11",
                request_count: sentRequests.length,
                used_usd: sentRequests.length * 0.04,
                remaining_usd: 20 - sentRequests.length * 0.04,
                disabled: false,
                status: "ok",
              };
            },
          },
        });

        controller.updateSettings({ concurrency: 2, quality: "high", exportFormat: "webp" });
        const addResult = controller.addFiles([
          { name: "a.png", type: "image/png", size: 100 },
          { name: "b.png", type: "image/png", size: 100 },
          { name: "c.png", type: "image/png", size: 100 },
          { name: "d.png", type: "image/png", size: 100 },
          { name: "e.png", type: "image/png", size: 100 },
          { name: "bad.pdf", type: "application/pdf", size: 50 },
        ]);
        const runSummary = await controller.runBatch({ prompt: "Pure white" });

        // Second controller: stop-on-402 cuts off remaining queued items
        const calls402 = [];
        const controller402 = bc.createBatchController({
          adapters: {
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              calls402.push(file.name);
              return {
                ok: false,
                status: 402,
                data: {
                  detail: "余额不足，已禁用",
                  balance: {
                    configured: true,
                    key_fingerprint: "fp2",
                    billing_month: "2026-11",
                    request_count: 10,
                    used_usd: 24.5,
                    remaining_usd: 0.5,
                    disabled: true,
                    status: "disabled",
                    disabled_reason: "余额不足，已禁用",
                  },
                },
              };
            },
            async refreshBalance() {
              return {
                configured: true,
                key_fingerprint: "fp2",
                billing_month: "2026-11",
                request_count: 10,
                used_usd: 24.5,
                remaining_usd: 0.5,
                disabled: true,
                status: "disabled",
              };
            },
          },
        });
        controller402.updateSettings({ concurrency: 1 });
        controller402.addFiles([
          { name: "p1.png", type: "image/png", size: 10 },
          { name: "p2.png", type: "image/png", size: 10 },
          { name: "p3.png", type: "image/png", size: 10 },
        ]);
        const summary402 = await controller402.runBatch({ prompt: "Pure white" });
        const statuses402 = controller402.getSnapshot().items.map((item) => item.status);

        // Third controller: 200 OK response whose balance flips disabled stops remaining items
        const callsDisabled = [];
        const controllerDisabled = bc.createBatchController({
          adapters: {
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              callsDisabled.push(file.name);
              return {
                ok: true,
                status: 200,
                data: {
                  filename: "bbbbbbbbbbbb_" + file.name,
                  url: "/api/download/bbbbbbbbbbbb_" + file.name,
                  created_at: 200,
                  cost_usd: 0.12,
                  balance: {
                    configured: true,
                    key_fingerprint: "fp3",
                    billing_month: "2026-11",
                    request_count: 8,
                    used_usd: 24.2,
                    remaining_usd: 0.8,
                    disabled: true,
                    status: "disabled",
                  },
                },
              };
            },
            async refreshBalance() {
              return {
                configured: true,
                key_fingerprint: "fp3",
                billing_month: "2026-11",
                request_count: 8,
                used_usd: 24.2,
                remaining_usd: 0.8,
                disabled: true,
                status: "disabled",
              };
            },
          },
        });
        controllerDisabled.updateSettings({ concurrency: 1 });
        controllerDisabled.addFiles([
          { name: "d1.png", type: "image/png", size: 10 },
          { name: "d2.png", type: "image/png", size: 10 },
        ]);
        const summaryDisabled = await controllerDisabled.runBatch({ prompt: "Pure white" });
        const statusesDisabled = controllerDisabled.getSnapshot().items.map((item) => item.status);

        return {
          addedCount: addResult.added.length,
          maxInFlight,
          sentCount: sentRequests.length,
          sentFirstSettings: sentRequests[0].settings,
          balanceRefreshes,
          runSummary,
          calls402,
          summary402,
          statuses402,
          callsDisabled,
          summaryDisabled,
          statusesDisabled,
        };
        """
    )

    assert result["addedCount"] == 5
    assert result["maxInFlight"] == 2
    assert result["sentCount"] == 5
    assert result["sentFirstSettings"] == {
        "model": "gpt-image-2.5-sunburst",
        "quality": "high",
        "concurrency": 2,
        "exportSize": "1000x1000",
        "exportFormat": "webp",
    }
    assert result["balanceRefreshes"] == 1
    assert result["runSummary"]["doneCount"] == 5
    assert result["runSummary"]["totalCount"] == 5
    assert result["runSummary"]["stoppedForBalance"] is False
    assert result["calls402"] == ["p1.png"]
    assert result["summary402"]["stoppedForBalance"] is True
    assert result["statuses402"] == ["error", "pending", "pending"]
    assert result["callsDisabled"] == ["d1.png"]
    assert result["summaryDisabled"]["stoppedForBalance"] is True
    assert result["statusesDisabled"] == ["done", "pending"]


@pytest.mark.node
def test_controller_rejects_out_of_order_stale_balance_snapshots_during_concurrent_batch() -> (
    None
):
    result = _run_node(
        """
        let releaseFirst;
        let releaseSecond;
        const firstPromise = new Promise((resolve) => { releaseFirst = resolve; });
        const secondPromise = new Promise((resolve) => { releaseSecond = resolve; });

        const controller = bc.createBatchController({
          adapters: {
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              if (file.name === "slow_older.png") {
                await firstPromise;
                return {
                  ok: true,
                  status: 200,
                  data: {
                    filename: "111111111111_slow.png",
                    url: "/api/download/111111111111_slow.png",
                    created_at: 1,
                    cost_usd: 0.04,
                    balance: {
                      configured: true,
                      key_fingerprint: "fp1",
                      billing_month: "2026-11",
                      request_count: 1,
                      used_usd: 0.04,
                      remaining_usd: 24.96,
                      disabled: false,
                      status: "ok",
                    },
                  },
                };
              }
              await secondPromise;
              return {
                ok: true,
                status: 200,
                data: {
                  filename: "222222222222_fast.png",
                  url: "/api/download/222222222222_fast.png",
                  created_at: 2,
                  cost_usd: 0.04,
                  balance: {
                    configured: true,
                    key_fingerprint: "fp1",
                    billing_month: "2026-11",
                    request_count: 2,
                    used_usd: 0.08,
                    remaining_usd: 24.92,
                    disabled: false,
                    status: "ok",
                  },
                },
              };
            },
          },
        });

        controller.updateSettings({ concurrency: 2 });
        controller.addFiles([
          { name: "slow_older.png", type: "image/png", size: 10 },
          { name: "fast_newer.png", type: "image/png", size: 10 },
        ]);
        const batchPromise = controller.runBatch({ prompt: "Pure white" });
        await new Promise((resolve) => setTimeout(resolve, 10));

        // Newer snapshot (count 2) resolves first, older snapshot (count 1) resolves second
        releaseSecond();
        await new Promise((resolve) => setTimeout(resolve, 10));
        const balanceAfterNewer = controller.getSnapshot().balance;

        releaseFirst();
        await batchPromise;
        const balanceAfterOlderArrived = controller.getSnapshot().balance;

        // Authoritative refresh can still replace balance (e.g. after manual offset recalibration)
        controller.applyBalanceSnapshot(
          {
            configured: true,
            key_fingerprint: "fp1",
            billing_month: "2026-11",
            request_count: 1,
            used_usd: 0.02,
            remaining_usd: 24.98,
            disabled: false,
            status: "ok",
          },
          { authoritative: true }
        );
        const balanceAfterAuthoritative = controller.getSnapshot().balance;

        return {
          balanceAfterNewer,
          balanceAfterOlderArrived,
          balanceAfterAuthoritative,
        };
        """
    )

    assert result["balanceAfterNewer"]["request_count"] == 2
    assert result["balanceAfterOlderArrived"]["request_count"] == 2
    assert result["balanceAfterOlderArrived"]["used_usd"] == pytest.approx(0.08)
    assert result["balanceAfterAuthoritative"]["request_count"] == 1
    assert result["balanceAfterAuthoritative"]["used_usd"] == pytest.approx(0.02)


@pytest.mark.node
def test_controller_heic_preview_bounded_concurrency_verification_cancellation_and_nonblocking_generation() -> (
    None
):
    result = _run_node(
        """
        let previewInFlight = 0;
        let previewPeak = 0;
        const queuedResolvers = [];
        const abortedNames = [];
        const revokedUrls = [];
        let urlSeq = 0;

        const controller = bc.createBatchController({
          previewConcurrency: 4,
          adapters: {
            createObjectUrl(blob) {
              urlSeq += 1;
              return `blob:preview_${urlSeq}_${blob.tag || "file"}`;
            },
            revokeObjectUrl(url) {
              revokedUrls.push(url);
            },
            async fetchSourcePreview(item, signal) {
              previewInFlight += 1;
              if (previewInFlight > previewPeak) previewPeak = previewInFlight;
              const release = () => {
                previewInFlight = Math.max(0, previewInFlight - 1);
              };
              if (item.name === "broken.heic") {
                release();
                throw new Error("HTTP 400");
              }
              if (item.name === "corrupt200.heic") {
                release();
                return { tag: "corrupt" };
              }
              if (item.name === "slow.heic" || item.name === "clear_me.heic") {
                return await new Promise((resolve, reject) => {
                  signal.addEventListener("abort", () => {
                    abortedNames.push(item.name);
                    release();
                    const err = new Error("Aborted");
                    err.name = "AbortError";
                    reject(err);
                  });
                });
              }
              return await new Promise((resolve, reject) => {
                const finish = () => {
                  release();
                  resolve({ tag: item.name });
                };
                signal.addEventListener("abort", () => {
                  abortedNames.push(item.name);
                  release();
                  const err = new Error("Aborted");
                  err.name = "AbortError";
                  reject(err);
                });
                queuedResolvers.push(finish);
              });
            },
            async verifyPreviewUrl(url) {
              if (url.includes("corrupt")) {
                throw new Error("decode failed");
              }
            },
            async generateImage({ file }) {
              return {
                ok: true,
                status: 200,
                data: {
                  filename: "cccccccccccc_" + file.name + ".png",
                  url: "/api/download/cccccccccccc_" + file.name + ".png",
                  created_at: 300,
                  cost_usd: 0.04,
                },
              };
            },
          },
        });

        // Add 6 HEIC files; concurrency cap must stay at 4
        controller.addFiles(
          Array.from({ length: 6 }, (_, idx) => ({
            name: `cap_${idx}.heic`,
            type: "",
            size: 100,
          }))
        );
        await new Promise((resolve) => setTimeout(resolve, 20));
        const capPeakBeforeRelease = previewPeak;
        while (queuedResolvers.length > 0) {
          const batch = queuedResolvers.splice(0, queuedResolvers.length);
          for (const fn of batch) fn();
          await new Promise((resolve) => setTimeout(resolve, 15));
        }
        const capPeakOverall = previewPeak;

        // Add broken, corrupt-200, and slow HEIC; generation proceeds even while slow preview is loading
        controller.addFiles([
          { name: "broken.heic", type: "image/heic", size: 100 },
          { name: "corrupt200.heic", type: "", size: 100 },
          { name: "slow.heic", type: "", size: 100 },
        ]);
        await new Promise((resolve) => setTimeout(resolve, 25));

        const slowBeforeRun = controller.getSnapshot().items.find((i) => i.name === "slow.heic");
        const slowRunResult = await controller.runItem(slowBeforeRun.uid, { prompt: "Pure white" });
        const snapAfterRun = controller.getSnapshot();
        const brokenItem = snapAfterRun.items.find((i) => i.name === "broken.heic");
        const corruptItem = snapAfterRun.items.find((i) => i.name === "corrupt200.heic");
        const slowAfterRun = snapAfterRun.items.find((i) => i.name === "slow.heic");

        // Removing slow item aborts its in-flight preview request
        const removedHandle = controller.removeItem(slowAfterRun.uid);
        await new Promise((resolve) => setTimeout(resolve, 15));

        // Restoring an item that was still loading re-enqueues its preview
        controller.restoreItem(removedHandle.item, removedHandle.index);
        await new Promise((resolve) => setTimeout(resolve, 15));

        // Clearing batch aborts any in-flight previews and revokes ready preview URLs
        controller.addFiles([{ name: "clear_me.heic", type: "", size: 100 }]);
        await new Promise((resolve) => setTimeout(resolve, 15));
        const clearResult = controller.clearBatch();
        await new Promise((resolve) => setTimeout(resolve, 15));

        return {
          capPeakBeforeRelease,
          capPeakOverall,
          slowRunResult,
          brokenStatus: brokenItem.previewStatus,
          corruptStatus: corruptItem.previewStatus,
          corruptRevoked: revokedUrls.some((u) => u.includes("corrupt")),
          slowStatusWhileLoading: slowAfterRun.previewStatus,
          slowGenStatus: slowAfterRun.status,
          abortedNames,
          clearResult,
          remainingCount: controller.getSnapshot().items.length,
        };
        """
    )

    assert result["capPeakBeforeRelease"] == 4
    assert result["capPeakOverall"] == 4
    assert result["slowRunResult"] == {"skipped": False, "status": "done"}
    assert result["brokenStatus"] == "error"
    assert result["corruptStatus"] == "error"
    assert result["corruptRevoked"] is True
    assert result["slowStatusWhileLoading"] == "loading"
    assert result["slowGenStatus"] == "done"
    assert result["abortedNames"].count("slow.heic") == 2
    assert "clear_me.heic" in result["abortedNames"]
    assert result["clearResult"] == {"cleared": True}
    assert result["remainingCount"] == 0


@pytest.mark.node
def test_controller_folder_export_zip_export_and_single_export_orchestration() -> None:
    result = _run_node(
        """
        const written = {};
        const removed = [];
        const progressSnapshots = [];
        const singleDownloads = [];
        const zipCalls = [];
        let folderSupported = true;
        let cancelPicker = false;

        const fakeDir = {
          name: "AliExpressMain",
          async *keys() {
            yield "mug_white.png";
          },
          async getFileHandle(name, opts) {
            if (!opts || !opts.create) throw new Error("expected create: true");
            return {
              async createWritable() {
                let chunks = [];
                return {
                  async write(data) {
                    if (data === "write-fail") throw new Error("disk full");
                    chunks.push(data);
                  },
                  async close() {
                    written[name] = chunks.join("");
                  },
                  async abort() {
                    chunks = [];
                  },
                };
              },
            };
          },
          async removeEntry(name) {
            removed.push(name);
          },
        };

        const controller = bc.createBatchController({
          adapters: {
            supportsFolderExport: () => folderSupported,
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              return {
                ok: true,
                status: 200,
                data: {
                  filename: `aaaaaaaaaaaa_${file.name}`,
                  export_filename: file.exportName,
                  url: `/api/download/${file.name}`,
                  source_url: `/api/sources/source-for-${file.name}.jpg`,
                  prompt: "Pure white",
                  created_at: 1,
                  cost_usd: 0.04,
                },
              };
            },
            async pickDirectory() {
              if (cancelPicker) {
                const err = new Error("user cancelled");
                err.name = "AbortError";
                throw err;
              }
              return fakeDir;
            },
            async fetchExportBlob(item) {
              if (item.name === "fetch_fail.png") throw new Error("HTTP 500");
              if (item.name === "disk_fail.png") return "write-fail";
              return "bytes:" + item.result.url;
            },
            async exportZip(filenames) {
              zipCalls.push(filenames);
            },
            downloadSingle(url, exportName) {
              singleDownloads.push({ url, exportName });
            },
          },
        });

        controller.subscribe((snap, event) => {
          if (event.type === "export_progress") {
            progressSnapshots.push({
              isExporting: snap.isExporting,
              progressText: snap.exportProgressText,
              disabled: snap.toolbarState.exportButton.disabled,
            });
          }
        });

        // 1 completed item triggers single download
        controller.addFiles([
          { name: "solo.png", exportName: "mug_white.png", type: "image/png", size: 10 },
        ]);
        await controller.runBatch({ prompt: "Pure white" });
        const singleRes = await controller.exportPrimary();

        // Add 3 more items (collision + fetch failure + disk failure) and run folder export
        controller.addFiles([
          { name: "fetch_fail.png", exportName: "fetch_white.png", type: "image/png", size: 10 },
          { name: "second_mug.png", exportName: "mug_white.png", type: "image/png", size: 10 },
          { name: "disk_fail.png", exportName: "disk_white.png", type: "image/png", size: 10 },
        ]);
        await controller.runBatch({ prompt: "Pure white" });
        const folderRes = await controller.exportPrimary();

        // Cancel picker
        cancelPicker = true;
        const cancelledRes = await controller.exportToFolder();
        cancelPicker = false;

        // Fallback to ZIP when folder export is unavailable
        folderSupported = false;
        const zipRes = await controller.exportPrimary();

        // Errors from exportPrimary tag the selected exportMode so callers show the right toast
        const folderErrorController = bc.createBatchController({
          adapters: {
            supportsFolderExport: () => true,
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              return {
                ok: true,
                status: 200,
                data: {
                  filename: `bbbbbbbbbbbb_${file.name}`,
                  url: `/api/download/${file.name}`,
                  created_at: 1,
                  cost_usd: 0.04,
                },
              };
            },
            async pickDirectory() {
              throw new Error("permission denied");
            },
            async fetchExportBlob() {
              return "bytes";
            },
          },
        });
        folderErrorController.addFiles([
          { name: "f1.png", type: "image/png", size: 10 },
          { name: "f2.png", type: "image/png", size: 10 },
        ]);
        await folderErrorController.runBatch({ prompt: "Pure white" });
        let folderErrorMode = null;
        try {
          await folderErrorController.exportPrimary();
        } catch (err) {
          folderErrorMode = err.exportMode;
        }

        const zipErrorController = bc.createBatchController({
          adapters: {
            supportsFolderExport: () => false,
            createObjectUrl(file) { return "blob:" + file.name; },
            revokeObjectUrl() {},
            async generateImage({ file }) {
              return {
                ok: true,
                status: 200,
                data: {
                  filename: `cccccccccccc_${file.name}`,
                  url: `/api/download/${file.name}`,
                  created_at: 1,
                  cost_usd: 0.04,
                },
              };
            },
            async exportZip() {
              throw new Error("ZIP 打包失败 (500)");
            },
          },
        });
        zipErrorController.addFiles([
          { name: "z1.png", type: "image/png", size: 10 },
          { name: "z2.png", type: "image/png", size: 10 },
        ]);
        await zipErrorController.runBatch({ prompt: "Pure white" });
        let zipErrorMode = null;
        let zipErrorMessage = null;
        try {
          await zipErrorController.exportPrimary();
        } catch (err) {
          zipErrorMode = err.exportMode;
          zipErrorMessage = err.message;
        }

        return {
          singleRes,
          singleDownloads,
          folderRes,
          written,
          removed,
          progressSnapshots,
          cancelledRes,
          zipRes,
          zipCalls,
          folderErrorMode,
          zipErrorMode,
          zipErrorMessage,
          finalIsExporting: controller.getSnapshot().isExporting,
        };
        """
    )

    assert result["singleRes"] == {
        "mode": "single",
        "exportName": "mug_white.png",
        "url": "/api/download/solo.png",
    }
    assert result["singleDownloads"] == [
        {"url": "/api/download/solo.png", "exportName": "mug_white.png"}
    ]
    assert result["folderRes"]["mode"] == "folder"
    assert result["folderRes"]["cancelled"] is False
    assert result["folderRes"]["saved"] == 2
    assert result["folderRes"]["failed"] == 2
    assert result["folderRes"]["total"] == 4
    assert result["folderRes"]["folderName"] == "AliExpressMain"
    assert result["written"] == {
        "mug_white_2.png": "bytes:/api/download/solo.png",
        "mug_white_3.png": "bytes:/api/download/second_mug.png",
    }
    assert result["removed"] == ["disk_white.png"]
    assert len(result["progressSnapshots"]) == 4
    assert all(
        snap["isExporting"] and snap["disabled"] for snap in result["progressSnapshots"]
    )
    assert result["cancelledRes"]["cancelled"] is True
    assert result["zipRes"] == {"mode": "zip", "count": 4}
    assert result["zipCalls"] == [
        [
            "aaaaaaaaaaaa_solo.png",
            "aaaaaaaaaaaa_fetch_fail.png",
            "aaaaaaaaaaaa_second_mug.png",
            "aaaaaaaaaaaa_disk_fail.png",
        ]
    ]
    assert result["folderErrorMode"] == "folder"
    assert result["zipErrorMode"] == "zip"
    assert result["zipErrorMessage"] == "ZIP 打包失败 (500)"
    assert result["finalIsExporting"] is False
