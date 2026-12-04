from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from product_studio.app import STATIC_DIR
from product_studio.catalog import list_public_models, list_public_presets
from product_studio.settings import FACTORY_DEFAULTS


def _find_chrome_binary() -> str | None:
    env_bin = os.getenv("CHROME_BIN")
    if env_bin and Path(env_bin).exists():
        return env_bin
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _run_chrome_probe(
    chrome_bin: str,
    static_dir: Path,
    mock_config: dict[str, Any],
    user_data_dir: Path,
    probe_body_js: str,
    *,
    width: int = 360,
    height: int = 740,
    mobile: bool = True,
) -> dict[str, Any]:
    script = r"""
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");

const chromeBin = process.argv[1];
const staticDir = process.argv[2];
const mockConfigJson = process.argv[3];
const userDataDir = process.argv[4];
const probeBodyJs = process.argv[5];
const viewport = JSON.parse(process.argv[6]);

function buildDocumentHtml() {
  const rawHtml = fs.readFileSync(path.join(staticDir, "index.html"), "utf-8");
  const css = fs.readFileSync(path.join(staticDir, "studio.css"), "utf-8");
  const batchControllerJs = fs.readFileSync(path.join(staticDir, "batch_controller.js"), "utf-8");
  const overlayStackJs = fs.readFileSync(path.join(staticDir, "overlay_stack.js"), "utf-8");
  const studioJs = fs.readFileSync(path.join(staticDir, "studio.js"), "utf-8");
  const faviconSvg = fs.readFileSync(path.join(staticDir, "favicon.svg"), "utf-8");
  const faviconDataUrl = `data:image/svg+xml;base64,${Buffer.from(faviconSvg, "utf-8").toString("base64")}`;
  const fetchStub = `
    window.fetch = async (url, options) => {
      const u = String(url);
      if (typeof window.__testFetchOverride === "function") {
        const custom = await window.__testFetchOverride(u, options);
        if (custom) return custom;
      }
      if (u.startsWith("/api/config")) {
        return new Response(${JSON.stringify(mockConfigJson)}, {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (u.startsWith("/api/history")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("Not Found", { status: 404 });
    };
  `;
  return rawHtml
    .replaceAll("/static/favicon.svg", faviconDataUrl)
    .replace('<link rel="stylesheet" href="/static/studio.css" />', () => `<style>${css}</style>`)
    .replace(
      '<script src="/static/batch_controller.js"></script>',
      () => `<script>${fetchStub}</script><script>${batchControllerJs}</script>`
    )
    .replace(
      '<script src="/static/overlay_stack.js"></script>',
      () => `<script>${overlayStackJs}</script>`
    )
    .replace(
      '<script src="/static/studio.js"></script>',
      () => `<script>${studioJs}</script>`
    );
}

function launchChrome() {
  return new Promise((resolve, reject) => {
    const proc = spawn(
      chromeBin,
      [
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--remote-debugging-port=0",
        `--user-data-dir=${userDataDir}`,
        "about:blank",
      ],
      { stdio: ["ignore", "pipe", "pipe"] }
    );
    let stderr = "";
    const timer = setTimeout(() => {
      proc.kill("SIGKILL");
      reject(new Error("Chrome CDP startup timeout: " + stderr));
    }, 10000);
    proc.stderr.on("data", (chunk) => {
      stderr += chunk.toString();
      const match = stderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) {
        clearTimeout(timer);
        resolve({ proc, browserWsUrl: match[1] });
      }
    });
    proc.on("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Chrome exited early (${code}): ${stderr}`));
    });
  });
}

function connectWs(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    let nextId = 1;
    const pending = new Map();
    ws.addEventListener("open", () => {
      resolve({
        send(method, params = {}) {
          return new Promise((res, rej) => {
            const id = nextId++;
            pending.set(id, { res, rej });
            ws.send(JSON.stringify({ id, method, params }));
          });
        },
        close() {
          ws.close();
        },
      });
    });
    ws.addEventListener("error", (err) => reject(err));
    ws.addEventListener("message", (event) => {
      const msg = JSON.parse(String(event.data));
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) rej(new Error(msg.error.message || JSON.stringify(msg.error)));
        else res(msg.result);
      }
    });
  });
}

async function main() {
  const { proc, browserWsUrl } = await launchChrome();
  try {
    const port = new URL(browserWsUrl).port;
    const listRes = await fetch(`http://127.0.0.1:${port}/json/list`);
    const targets = await listRes.json();
    const pageTarget = targets.find((t) => t.type === "page");
    if (!pageTarget || !pageTarget.webSocketDebuggerUrl) {
      throw new Error("No inspectable Chrome page target found");
    }
    const cdp = await connectWs(pageTarget.webSocketDebuggerUrl);
    try {
      await cdp.send("Page.enable");
      await cdp.send("Emulation.setDeviceMetricsOverride", {
        width: viewport.width,
        height: viewport.height,
        deviceScaleFactor: viewport.mobile ? 2 : 1,
        mobile: viewport.mobile,
      });
      const tree = await cdp.send("Page.getFrameTree");
      await cdp.send("Page.setDocumentContent", {
        frameId: tree.frameTree.frame.id,
        html: buildDocumentHtml(),
      });

      const evalResult = await cdp.send("Runtime.evaluate", {
        awaitPromise: true,
        returnByValue: true,
        expression: `(async () => {
          const deadline = Date.now() + 5000;
          while (document.querySelectorAll('#presetGrid .preset-card').length === 0 && Date.now() < deadline) {
            await new Promise((r) => setTimeout(r, 40));
          }
          ${probeBodyJs}
        })()`,
      });

      if (evalResult.exceptionDetails) {
        throw new Error("Page eval error: " + JSON.stringify(evalResult.exceptionDetails));
      }
      process.stdout.write(JSON.stringify(evalResult.result.value));
    } finally {
      cdp.close();
    }
  } finally {
    proc.kill("SIGKILL");
    await new Promise((resolve) => proc.once("exit", resolve));
  }
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
    completed = subprocess.run(
        [
            "node",
            "-e",
            script,
            chrome_bin,
            str(static_dir),
            json.dumps(mock_config),
            str(user_data_dir),
            probe_body_js,
            json.dumps({"width": width, "height": height, "mobile": mobile}),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"Chrome layout probe failed (code {completed.returncode}): {completed.stderr}"
        )
    return json.loads(completed.stdout)


def _make_mock_config(global_defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    defaults = FACTORY_DEFAULTS.model_dump()
    return {
        "api_configured": True,
        "presets": list_public_presets(),
        "models": list_public_models(),
        "factory_defaults": defaults,
        "global_defaults": global_defaults if global_defaults is not None else defaults,
        "balance": {
            "configured": True,
            "status": "ok",
            "disabled": False,
            "billing_month": "2026-11",
            "timezone": "UTC",
            "monthly_budget_usd": 25.0,
            "used_usd": 2.5,
            "remaining_usd": 22.5,
            "request_count": 5,
            "warn_threshold_usd": 5.0,
            "disable_threshold_usd": 1.0,
            "offset_used_usd": 0.0,
            "next_reset_at": "2026-12-01T00:00:00Z",
        },
    }


@pytest.mark.browser
@pytest.mark.node
def test_desktop_viewport_layout_breakpoints_and_server_pricing_labels(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    saved_global_defaults = {
        **FACTORY_DEFAULTS.model_dump(),
        "model": "gpt-image-2.6-sunburst",
    }
    probe_js = """
      const headerRect = document.getElementById("studioHeader").getBoundingClientRect();
      const dropRect = document.getElementById("dropzone").getBoundingClientRect();
      const dockDisplay = getComputedStyle(document.getElementById("mobileActionDock")).display;
      const toolbarPosition = getComputedStyle(document.getElementById("toolbar")).position;
      const qualityLabelsOnInit = Array.from(
        document.getElementById("qualitySelect").options
      ).map((o) => o.textContent);

      // Drop a Source Image via standard DOM FileList event and confirm card renders without overflow
      const dt = new DataTransfer();
      dt.items.add(new File([new Uint8Array([137, 80, 78, 71])], "sku.png", { type: "image/png" }));
      const dropEvent = new Event("drop", { bubbles: true, cancelable: true });
      Object.defineProperty(dropEvent, "dataTransfer", { value: dt });
      document.getElementById("dropzone").dispatchEvent(dropEvent);
      await new Promise((r) => setTimeout(r, 40));

      const dockDisplayWithBatch = getComputedStyle(
        document.getElementById("mobileActionDock")
      ).display;
      const cardCount = document.querySelectorAll("#cardGrid .item-card").length;

      return {
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
        headerHeight: headerRect.height,
        dropzoneAboveFold: dropRect.top < window.innerHeight,
        dockDisplay,
        dockDisplayWithBatch,
        toolbarPosition,
        qualityLabelsOnInit,
        cardCount,
      };
    """
    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(saved_global_defaults),
        tmp_path / "chrome-desktop",
        probe_js,
        width=1280,
        height=840,
        mobile=False,
    )

    assert result["scrollWidth"] <= result["clientWidth"]
    assert result["headerHeight"] <= 96
    assert result["dropzoneAboveFold"] is True
    assert result["dockDisplay"] == "none"
    assert result["dockDisplayWithBatch"] == "none"
    assert result["toolbarPosition"] == "sticky"
    assert result["cardCount"] == 1
    assert result["qualityLabelsOnInit"] == [
        "low（快速省钱 · 约 $0.035/张）",
        "medium（主力推荐 · 约 $0.07/张）",
        "high（最高细节 · 约 $0.12/张）",
    ]


@pytest.mark.browser
@pytest.mark.node
def test_mobile_viewport_layout_sticky_dock_non_occlusion_and_ergonomics(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    probe_js = """
      const gridRect = document.getElementById("presetGrid").getBoundingClientRect();
      const descRect = document.getElementById("activePresetDesc").getBoundingClientRect();
      const dropRect = document.getElementById("dropzone").getBoundingClientRect();
      const headerRect = document.getElementById("studioHeader").getBoundingClientRect();

      const initial = {
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
        headerHeight: headerRect.height,
        promptHiddenInitially: document.getElementById("promptEditorBody").hidden,
        descBelowRail: descRect.top >= gridRect.bottom - 1,
        dropzoneAboveFold: dropRect.top < window.innerHeight,
        dockHiddenWhenEmpty: document.getElementById("mobileActionDock").hidden,
      };

      // Add multiple Source Images through DOM drop event and verify sticky mobile dock non-occlusion
      const dt = new DataTransfer();
      for (let i = 0; i < 4; i += 1) {
        dt.items.add(new File([new Uint8Array([137, 80, 78, 71])], `sample_${i}.png`, { type: "image/png" }));
      }
      const dropEvent = new Event("drop", { bubbles: true, cancelable: true });
      Object.defineProperty(dropEvent, "dataTransfer", { value: dt });
      document.getElementById("dropzone").dispatchEvent(dropEvent);
      await new Promise((r) => setTimeout(r, 50));

      const dock = document.getElementById("mobileActionDock");
      const dockVisibleWithBatch = !dock.hidden && getComputedStyle(dock).display !== "none";
      window.scrollTo(0, document.documentElement.scrollHeight);
      await new Promise((r) => setTimeout(r, 40));
      const dockRect = dock.getBoundingClientRect();
      const cards = document.querySelectorAll("#cardGrid .item-card");
      const lastCardRect = cards[cards.length - 1].getBoundingClientRect();
      const lastCardClearOfDock = lastCardRect.bottom <= dockRect.top + 1;

      // Balance mobile sheet sits above mobile dock and receives hits
      document.getElementById("balanceStatus").click();
      await new Promise((r) => setTimeout(r, 50));
      const sheet = document.getElementById("balancePopover");
      const sheetRect = sheet.getBoundingClientRect();
      const hitX = Math.floor(sheetRect.left + sheetRect.width / 2);
      const hitY = Math.floor(Math.min(window.innerHeight - 10, sheetRect.bottom - 12));
      const hitEl = document.elementFromPoint(hitX, hitY);
      const balanceSheetOnTop = Boolean(hitEl && sheet.contains(hitEl));
      const balanceOverlayLocked = document.body.classList.contains("overlay-open");
      document.getElementById("closeBalanceSheetBtn").click();
      await new Promise((r) => setTimeout(r, 30));
      const overlayUnlockedAfterClose = !document.body.classList.contains("overlay-open");

      document.getElementById("promptDisclosureToggle").click();
      const fontSizes = {
        promptTextarea: parseFloat(getComputedStyle(document.getElementById("promptInput")).fontSize),
        modelSelect: parseFloat(getComputedStyle(document.getElementById("modelSelect")).fontSize),
        dialogInput: parseFloat(getComputedStyle(document.getElementById("appDialogInput")).fontSize),
        compareSlider: parseFloat(getComputedStyle(document.getElementById("compareSlider")).fontSize),
      };

      // Collapsing prompt with empty content auto-expands and focuses on clicking run
      document.getElementById("promptDisclosureToggle").click();
      document.getElementById("promptInput").value = "   ";
      document.getElementById("mobileRunBatchBtn").click();
      await new Promise((r) => setTimeout(r, 60));
      const autoExpandedOnEmpty = !document.getElementById("promptEditorBody").hidden;
      const focusedOnEmpty = document.activeElement === document.getElementById("promptInput");

      return {
        initial,
        dockVisibleWithBatch,
        lastCardClearOfDock,
        balanceSheetOnTop,
        balanceOverlayLocked,
        overlayUnlockedAfterClose,
        fontSizes,
        autoExpandedOnEmpty,
        focusedOnEmpty,
      };
    """
    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-mobile",
        probe_js,
        width=360,
        height=740,
        mobile=True,
    )

    initial = result["initial"]
    assert initial["scrollWidth"] <= initial["clientWidth"]
    assert initial["headerHeight"] <= 64
    assert initial["promptHiddenInitially"] is True
    assert initial["descBelowRail"] is True
    assert initial["dropzoneAboveFold"] is True
    assert initial["dockHiddenWhenEmpty"] is True

    assert result["dockVisibleWithBatch"] is True
    assert result["lastCardClearOfDock"] is True
    assert result["balanceSheetOnTop"] is True
    assert result["balanceOverlayLocked"] is True
    assert result["overlayUnlockedAfterClose"] is True

    for control, px in result["fontSizes"].items():
        assert px >= 16.0, f"{control} computed font-size {px}px < 16px on mobile"

    assert result["autoExpandedOnEmpty"] is True
    assert result["focusedOnEmpty"] is True


@pytest.mark.browser
@pytest.mark.node
def test_nested_overlay_focus_restoration_escape_and_scroll_lock_in_browser(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    probe_js = """
      const waitFrame = () =>
        new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));

      // 1) Open advanced drawer via button click, nest confirmation dialog on top via standard flow
      const drawerTrigger = document.getElementById("advancedSettingsBtn");
      drawerTrigger.focus();
      drawerTrigger.click();
      await waitFrame();
      const focusInDrawer = document.activeElement ? document.activeElement.id : null;

      const modelSelect = document.getElementById("modelSelect");
      modelSelect.focus();
      const dialogPromise = openAppDialog({
        title: "确认",
        message: "嵌套弹窗测试",
      });
      await waitFrame();
      const focusInDialog = document.activeElement ? document.activeElement.id : null;
      const lockedWithBoth = document.body.classList.contains("overlay-open");

      // Tab wraps inside confirmation dialog
      const dialogConfirmBtn = document.getElementById("appDialogConfirmBtn");
      dialogConfirmBtn.focus();
      const tabEvent = new KeyboardEvent("keydown", {
        key: "Tab",
        bubbles: true,
        cancelable: true,
      });
      window.dispatchEvent(tabEvent);
      const dialogTabWrapped =
        tabEvent.defaultPrevented &&
        document.getElementById("appDialog").contains(document.activeElement) &&
        document.activeElement !== dialogConfirmBtn;

      // Escape dismisses only the top confirmation dialog and restores focus inside the drawer
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      const dialogResult = await dialogPromise;
      await waitFrame();
      const dialogClosed = !document.getElementById("appDialog").classList.contains("open");
      const drawerStillOpen = document
        .getElementById("advancedDrawerBackdrop")
        .classList.contains("open");
      const lockedAfterDialogClose = document.body.classList.contains("overlay-open");
      const focusRestoredToDrawerControl = document.activeElement
        ? document.activeElement.id
        : null;

      // Second Escape dismisses the drawer and restores focus to #advancedSettingsBtn
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await waitFrame();
      const drawerClosed = !document
        .getElementById("advancedDrawerBackdrop")
        .classList.contains("open");
      const unlockedAfterDrawerClose = !document.body.classList.contains("overlay-open");
      const focusRestoredToDrawerTrigger = document.activeElement
        ? document.activeElement.id
        : null;

      // 2) Open compare modal through real generation + card button click, nest dialog, close in sequence
      window.__testFetchOverride = async (url) => {
        if (url === "/api/generate") {
          return new Response(
            JSON.stringify({
              filename: "aaaaaaaaaaaa_item_white.png",
              export_filename: "item_white.png",
              url: "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7#product",
              created_at: 1,
              output_size: "1000x1000",
              size_kb: 10.0,
              cost_usd: 0.04,
              prompt: "批量生成\\n保留文字",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        return null;
      };
      const dt = new DataTransfer();
      const gif = Uint8Array.from(atob("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"), (char) => char.charCodeAt(0));
      dt.items.add(new File([gif], "item.gif", { type: "image/gif" }));
      const dropEvent = new Event("drop", { bubbles: true, cancelable: true });
      Object.defineProperty(dropEvent, "dataTransfer", { value: dt });
      document.getElementById("dropzone").dispatchEvent(dropEvent);
      await new Promise((r) => setTimeout(r, 30));
      document.querySelector('#cardGrid .item-card button[data-role="single-run"]').click();
      const genDeadline = Date.now() + 3000;
      while (!document.querySelector("#cardGrid .item-card .img-pane-trigger") && Date.now() < genDeadline) {
        await new Promise((r) => setTimeout(r, 25));
      }
      const compareTrigger = document.querySelector("#cardGrid .item-card .img-pane-trigger");
      compareTrigger.focus();
      compareTrigger.click();
      await waitFrame();
      const batchViewer = document.getElementById("modalPromptViewer");
      const batchPromptCollapsed = !batchViewer.hidden && !batchViewer.open;
      batchViewer.querySelector("summary").click();
      const batchPromptMatches =
        batchViewer.open && document.getElementById("modalPromptText").textContent === "批量生成\\n保留文字";
      const batchComparesLocalSource = !document.getElementById("compareSlider").hidden &&
        document.getElementById("modalOrigImg").src.startsWith("blob:");
      const compareCloseBtn = document.getElementById("closeModalBtn");
      compareCloseBtn.focus();

      const nestedCompareDialog = openAppDialog({
        title: "对比弹窗上层确认",
        message: "确认关闭",
      });
      await waitFrame();
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await nestedCompareDialog;
      await waitFrame();
      const focusBackInCompare = document.activeElement ? document.activeElement.id : null;
      const compareStillOpen = document.getElementById("compareModal").classList.contains("open");

      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await waitFrame();
      const compareClosed = !document.getElementById("compareModal").classList.contains("open");
      const focusBackToCompareTrigger = document.activeElement === compareTrigger;

      // 3) Mobile balance sheet Escape dismissal restores focus to #balanceStatus
      const balanceTrigger = document.getElementById("balanceStatus");
      balanceTrigger.focus();
      balanceTrigger.click();
      await waitFrame();
      const focusInBalanceSheet = document.activeElement ? document.activeElement.id : null;
      const balanceLocked = document.body.classList.contains("overlay-open");
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await waitFrame();
      const balanceClosed = document.getElementById("balancePopover").hidden;
      const balanceUnlocked = !document.body.classList.contains("overlay-open");
      const focusBackToBalanceTrigger = document.activeElement ? document.activeElement.id : null;

      return {
        focusInDrawer,
        focusInDialog,
        lockedWithBoth,
        dialogTabWrapped,
        dialogResult,
        dialogClosed,
        drawerStillOpen,
        lockedAfterDialogClose,
        focusRestoredToDrawerControl,
        drawerClosed,
        unlockedAfterDrawerClose,
        focusRestoredToDrawerTrigger,
        batchPromptCollapsed,
        batchPromptMatches,
        batchComparesLocalSource,
        focusBackInCompare,
        compareStillOpen,
        compareClosed,
        focusBackToCompareTrigger,
        focusInBalanceSheet,
        balanceLocked,
        balanceClosed,
        balanceUnlocked,
        focusBackToBalanceTrigger,
      };
    """
    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-overlays",
        probe_js,
        width=360,
        height=740,
        mobile=True,
    )

    assert result == {
        "focusInDrawer": "closeAdvancedBtn",
        "focusInDialog": "appDialogConfirmBtn",
        "lockedWithBoth": True,
        "dialogTabWrapped": True,
        "dialogResult": None,
        "dialogClosed": True,
        "drawerStillOpen": True,
        "lockedAfterDialogClose": True,
        "focusRestoredToDrawerControl": "modelSelect",
        "drawerClosed": True,
        "unlockedAfterDrawerClose": True,
        "focusRestoredToDrawerTrigger": "advancedSettingsBtn",
        "batchPromptCollapsed": True,
        "batchPromptMatches": True,
        "batchComparesLocalSource": True,
        "focusBackInCompare": "closeModalBtn",
        "compareStillOpen": True,
        "compareClosed": True,
        "focusBackToCompareTrigger": True,
        "focusInBalanceSheet": "closeBalanceSheetBtn",
        "balanceLocked": True,
        "balanceClosed": True,
        "balanceUnlocked": True,
        "focusBackToBalanceTrigger": "balanceStatus",
    }


@pytest.mark.browser
@pytest.mark.node
def test_history_compares_retained_source_and_discloses_exact_submitted_prompt(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    probe_js = r"""
      const pixel = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
      const sourceUrl = `${pixel}#source`;
      const productUrl = `${pixel}#product`;
      const prompt = "保持包装\n保留  文字 <b>字样</b>";
      const base = { url: productUrl, output_size: "1000x1000", created_at: 1 };
      window.__testFetchOverride = async (url) => url.startsWith("/api/history")
        ? Response.json({ items: [
            { ...base, orig_name: "手机.heic", source_url: sourceUrl, prompt },
            { ...base, orig_name: "源图已删除.png", prompt: "保留标签" },
            { ...base, orig_name: "旧记录.jpg" },
          ] })
        : null;
      let copied;
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { async writeText(value) { copied = value; } },
      });
      document.getElementById("tabHistory").click();
      const historyGrid = document.getElementById("historyGrid");
      const historyDeadline = Date.now() + 3000;
      while (!historyGrid.querySelector(".img-pane-trigger") && Date.now() < historyDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      const trigger = historyGrid.querySelector(".img-pane-trigger");
      if (!trigger) throw new Error(historyGrid.textContent);
      trigger.focus();
      trigger.click();
      const byId = (id) => document.getElementById(id);
      const stage = byId("sliderStage");
      const range = byId("compareSlider");
      const sourceImage = byId("modalOrigImg");
      const productImage = byId("modalResultImg");
      await Promise.all([sourceImage.decode(), productImage.decode()]);
      const comparesImages =
        !range.hidden && !stage.classList.contains("single-mode") &&
        sourceImage.src === sourceUrl && productImage.src === productUrl;
      range.value = "25";
      range.dispatchEvent(new Event("input", { bubbles: true }));
      const sliderMoves = byId("sliderAfterWrap").style.clipPath === "inset(0px 0px 0px 25%)";
      document.querySelector('#compareModal [data-bg="dark"]').click();
      byId("modalSafeFrameToggle").click();
      const inspectWorks = stage.dataset.inspectBg === "dark" && stage.dataset.safeFrame === "on";

      const viewer = byId("modalPromptViewer");
      const text = byId("modalPromptText");
      const collapsedByDefault = !viewer.hidden && !viewer.open;
      viewer.querySelector("summary").click();
      const promptMatches = viewer.open && text.textContent === prompt && !text.querySelector("b");
      byId("modalCopyPromptBtn").click();
      await new Promise((resolve) => setTimeout(resolve, 0));
      Object.defineProperty(navigator, "clipboard", { value: undefined });
      let copiedOnHttp;
      document.execCommand = (command) => {
        if (command !== "copy") return false;
        copiedOnHttp = getSelection().toString();
        return true;
      };
      byId("modalCopyPromptBtn").click();

      byId("modalNextBtn").click();
      const missingSourceKeepsPrompt = range.hidden && stage.classList.contains("single-mode") &&
        !viewer.hidden && !viewer.open && text.textContent === "保留标签";
      byId("modalNextBtn").click();
      const legacyPreview = range.hidden && stage.classList.contains("single-mode") && viewer.hidden;
      byId("modalPrevBtn").click();
      byId("modalPrevBtn").click();
      const comparisonRestored = !range.hidden && !viewer.hidden && !viewer.open &&
        range.value === "50" && stage.dataset.inspectBg === "dark" && stage.dataset.safeFrame === "on";
      viewer.querySelector("summary").click();
      byId("closeModalBtn").click();
      const closeResetsViewer = viewer.hidden && !viewer.open && text.textContent === "";
      const focusRestored = document.activeElement === trigger;
      return {
        comparesImages, sliderMoves, inspectWorks, collapsedByDefault, promptMatches,
        copied, copiedOnHttp, missingSourceKeepsPrompt, legacyPreview, comparisonRestored, closeResetsViewer,
        focusRestored,
      };
    """
    assert _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-history",
        probe_js,
    ) == {
        "comparesImages": True,
        "sliderMoves": True,
        "inspectWorks": True,
        "collapsedByDefault": True,
        "promptMatches": True,
        "copied": "保持包装\n保留  文字 <b>字样</b>",
        "copiedOnHttp": "保持包装\n保留  文字 <b>字样</b>",
        "missingSourceKeepsPrompt": True,
        "legacyPreview": True,
        "comparisonRestored": True,
        "closeResetsViewer": True,
        "focusRestored": True,
    }
