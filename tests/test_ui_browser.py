from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from product_studio.app import MODELS, PRESETS, STATIC_DIR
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

function buildDocumentHtml() {
  const rawHtml = fs.readFileSync(path.join(staticDir, "index.html"), "utf-8");
  const css = fs.readFileSync(path.join(staticDir, "studio.css"), "utf-8");
  const uiLogicJs = fs.readFileSync(path.join(staticDir, "ui_logic.js"), "utf-8");
  const studioJs = fs.readFileSync(path.join(staticDir, "studio.js"), "utf-8");
  const faviconSvg = fs.readFileSync(path.join(staticDir, "favicon.svg"), "utf-8");
  const faviconDataUrl = `data:image/svg+xml;base64,${Buffer.from(faviconSvg, "utf-8").toString("base64")}`;
  const fetchStub = `
    window.fetch = async (url) => {
      const u = String(url);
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
      '<script src="/static/ui_logic.js"></script>',
      () => `<script>${fetchStub}</script><script>${uiLogicJs}</script>`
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
    const onceListeners = new Map();
    const onListeners = new Map();
    ws.addEventListener("open", () => {
      resolve({
        send(method, params = {}) {
          return new Promise((res, rej) => {
            const id = nextId++;
            pending.set(id, { res, rej });
            ws.send(JSON.stringify({ id, method, params }));
          });
        },
        onEvent(name, fn) {
          const list = onListeners.get(name) || [];
          list.push(fn);
          onListeners.set(name, list);
        },
        onceEvent(name, timeoutMs = 8000) {
          return new Promise((res, rej) => {
            const timer = setTimeout(() => rej(new Error(`Timeout waiting for ${name}`)), timeoutMs);
            const list = onceListeners.get(name) || [];
            list.push((params) => {
              clearTimeout(timer);
              res(params);
            });
            onceListeners.set(name, list);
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
      } else if (msg.method) {
        if (onListeners.has(msg.method)) {
          for (const fn of onListeners.get(msg.method)) fn(msg.params);
        }
        if (onceListeners.has(msg.method)) {
          const handlers = onceListeners.get(msg.method);
          onceListeners.delete(msg.method);
          for (const fn of handlers) fn(msg.params);
        }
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
        width: 360,
        height: 740,
        deviceScaleFactor: 2,
        mobile: true,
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
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"Chrome mobile probe failed (code {completed.returncode}): {completed.stderr}"
        )
    return json.loads(completed.stdout)


def _make_mock_config(global_defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    defaults = FACTORY_DEFAULTS.model_dump()
    return {
        "api_configured": True,
        "presets": PRESETS,
        "models": MODELS,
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
def test_mobile_viewport_layout_stacking_and_ergonomics(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    probe_js = """
      const gridRect = document.getElementById('presetGrid').getBoundingClientRect();
      const descRect = document.getElementById('activePresetDesc').getBoundingClientRect();
      const dropRect = document.getElementById('dropzone').getBoundingClientRect();
      const headerRect = document.getElementById('studioHeader').getBoundingClientRect();

      const initial = {
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
        headerHeight: headerRect.height,
        promptHiddenInitially: document.getElementById('promptEditorBody').hidden,
        descBelowRail: descRect.top >= gridRect.bottom - 1,
        dropzoneAboveFold: dropRect.top < window.innerHeight,
        dockHiddenWhenEmpty: document.getElementById('mobileActionDock').hidden,
      };

      const file = new File([new Uint8Array([137, 80, 78, 71])], 'sample.png', { type: 'image/png' });
      addFiles([file]);
      await new Promise((r) => setTimeout(r, 40));
      const dockVisibleWithBatch = !document.getElementById('mobileActionDock').hidden;

      toggleBalancePopover(true);
      await new Promise((r) => setTimeout(r, 50));
      const sheet = document.getElementById('balancePopover');
      const sheetRect = sheet.getBoundingClientRect();
      const hitX = Math.floor(sheetRect.left + sheetRect.width / 2);
      const hitY = Math.floor(Math.min(window.innerHeight - 10, sheetRect.bottom - 12));
      const hitEl = document.elementFromPoint(hitX, hitY);
      const balanceSheetOnTop = Boolean(hitEl && sheet.contains(hitEl));
      const balanceOverlayLocked = document.body.classList.contains('overlay-open');
      toggleBalancePopover(false);
      await new Promise((r) => setTimeout(r, 30));
      const overlayUnlockedAfterClose = !document.body.classList.contains('overlay-open');

      setPromptEditorOpen(true);
      const fontSizes = {
        promptTextarea: parseFloat(getComputedStyle(document.getElementById('promptInput')).fontSize),
        modelSelect: parseFloat(getComputedStyle(document.getElementById('modelSelect')).fontSize),
        dialogInput: parseFloat(getComputedStyle(document.getElementById('appDialogInput')).fontSize),
        compareSlider: parseFloat(getComputedStyle(document.getElementById('compareSlider')).fontSize),
      };

      setPromptEditorOpen(false);
      document.getElementById('promptInput').value = '   ';
      await startOrStopBatch();
      await new Promise((r) => setTimeout(r, 60));
      const autoExpandedOnEmpty = !document.getElementById('promptEditorBody').hidden;
      const focusedOnEmpty = document.activeElement === document.getElementById('promptInput');

      return {
        initial,
        dockVisibleWithBatch,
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
        tmp_path / "chrome-profile",
        probe_js,
    )

    initial = result["initial"]
    assert initial["scrollWidth"] <= initial["clientWidth"]
    assert initial["headerHeight"] <= 64
    assert initial["promptHiddenInitially"] is True
    assert initial["descBelowRail"] is True
    assert initial["dropzoneAboveFold"] is True
    assert initial["dockHiddenWhenEmpty"] is True

    assert result["dockVisibleWithBatch"] is True
    assert result["balanceSheetOnTop"] is True
    assert result["balanceOverlayLocked"] is True
    assert result["overlayUnlockedAfterClose"] is True

    for control, px in result["fontSizes"].items():
        assert px >= 16.0, f"{control} computed font-size {px}px < 16px on mobile"

    assert result["autoExpandedOnEmpty"] is True
    assert result["focusedOnEmpty"] is True


@pytest.mark.browser
@pytest.mark.node
def test_quality_option_labels_sync_across_model_lifecycle(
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
      const readQualityLabels = () =>
        Array.from(document.getElementById('qualitySelect').options).map((o) => o.textContent);
      const labelsOnInit = readQualityLabels();

      const modelSelectEl = document.getElementById('modelSelect');
      modelSelectEl.value = 'gpt-image-2.5-flare';
      modelSelectEl.dispatchEvent(new Event('change'));
      const labelsAfterChange = readQualityLabels();

      revertToGlobalDefaults();
      const labelsAfterRevert = readQualityLabels();

      resetToFactoryDefaults();
      const labelsAfterReset = readQualityLabels();

      return {
        labelsOnInit,
        labelsAfterChange,
        labelsAfterRevert,
        labelsAfterReset,
      };
    """
    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(saved_global_defaults),
        tmp_path / "chrome-profile-quality",
        probe_js,
    )

    expected_25 = [
        "low（快速省钱 · 约 $0.015/张）",
        "medium（主力推荐 · 约 $0.04/张）",
        "high（最高细节 · 约 $0.12/张）",
    ]
    expected_26 = [
        "low（快速省钱 · 约 $0.035/张）",
        "medium（主力推荐 · 约 $0.07/张）",
        "high（最高细节 · 约 $0.12/张）",
    ]
    assert result["labelsOnInit"] == expected_26
    assert result["labelsAfterChange"] == expected_25
    assert result["labelsAfterRevert"] == expected_26
    assert result["labelsAfterReset"] == expected_25
