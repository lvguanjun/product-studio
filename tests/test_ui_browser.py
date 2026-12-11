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

pytestmark = [
    pytest.mark.browser,
    pytest.mark.node,
    pytest.mark.skipif(
        os.getenv("CI", "").lower() != "true",
        reason="Browser tests run in CI only",
    ),
]


def _find_chrome_binary() -> str | None:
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


BATCH_REFINEMENT_PROBE = r"""
      const byId = (id) => document.getElementById(id);
      const gif = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
      const pixel = `data:image/gif;base64,${gif}`;
      const prompt = "Full prompt\nexact  spacing <b>badge</b>";
      let createdAt = 0;
      const product = (id, root_id = id, parent_id = null, edit_instruction = null) => ({
        id, root_id, parent_id, edit_instruction, prompt, url: `${pixel}#${id}`,
        source_url: `${pixel}#source`, model: "gpt-image-2.6-sunburst", quality: "high",
        filename: `${id}_product_white.png`, export_filename: "product_white.png",
        created_at: ++createdAt, output_size: "1000x1000",
      });
      const waitFor = async (predicate) => {
        for (let attempt = 0; attempt < 150; attempt++) {
          if (predicate()) return;
          await new Promise((resolve) => setTimeout(resolve, 20));
        }
        throw new Error(`Timed out: ${predicate}`);
      };
      const addBatch = async (...names) => {
        const input = byId("fileInput");
        const files = new DataTransfer();
        const bytes = Uint8Array.from(atob(gif), (char) => char.charCodeAt(0));
        for (const name of names) files.items.add(new File([bytes], name, { type: "image/gif" }));
        input.files = files.files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
        document.querySelectorAll('#cardGrid [data-role="single-run"]').forEach((btn) => btn.click());
        await waitFor(() => document.querySelectorAll("#cardGrid .img-pane-trigger").length === names.length);
      };
"""


@pytest.mark.browser
@pytest.mark.node
@pytest.mark.parametrize(
    ("width", "height", "mobile"),
    [
        (1280, 768, False),
        (1440, 900, False),
        (899, 768, False),
        (390, 844, True),
        (375, 667, True),
    ],
)
def test_compare_shows_inspection_and_refinement_above_the_fold(
    tmp_path: Path, width: int, height: int, mobile: bool
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-compare-layout",
        BATCH_REFINEMENT_PROBE
        + r"""
      const root = product("mug");
      const revision = product("mug-edit", root.id, root.id);
      window.__testFetchOverride = (url) => url.startsWith("/api/history") ? Response.json({
        items: [
          { ...revision, orig_name: "mug.gif", revision_count: 2, revisions: [root, revision] },
          { ...product("box"), orig_name: "box.gif" },
        ],
      }) : null;
      byId("tabHistory").click();
      await waitFor(() => document.querySelectorAll("#historyGrid .img-pane-trigger").length === 2);
      document.querySelector("#historyGrid .img-pane-trigger").click();
      const modal = byId("compareModal");
      const box = modal.querySelector(".modal-box");
      const body = modal.querySelector(".modal-body");
      const footer = modal.querySelector(".modal-foot-row");
      const form = byId("compareRefinementForm");
      const stage = byId("sliderStage").getBoundingClientRect();
      const formRect = form.getBoundingClientRect();
      const inside = (element) => {
        const { top, bottom, left, right, width, height } = element.getBoundingClientRect();
        return width > 0 && height > 0 && top >= 0 && bottom <= innerHeight + 1 &&
          left >= 0 && right <= innerWidth + 1;
      };
      const aboveFold = [byId("sliderStage"), byId("compareSlider"), form,
        byId("refinementInstruction"), byId("submitRefinement"), byId("refinementParametersToggle"),
        footer].every(inside);
      const overflows = [box, ...box.querySelectorAll("div, form, details")]
        .filter((element) => element.clientWidth && element.scrollWidth > element.clientWidth + 1)
        .map((element) => element.id || element.className);
      const wide = innerWidth >= 900;
      return {
        aboveFold, overflows,
        stageSize: [stage.width, stage.height],
        occupiedHeight: [box.querySelector(".modal-head"), box.querySelector(".modal-inspect-row"),
          byId("compareSlider"), box.querySelector(".compare-sidebar"), form, footer]
          .map((element) => Math.round(element.getBoundingClientRect().height)),
        bodyFits: body.scrollHeight <= body.clientHeight + 1,
        formPlaced: wide
          ? formRect.left >= stage.right && formRect.top < stage.top &&
            formRect.bottom <= byId("compareRevisions").getBoundingClientRect().top
          : !body.contains(form) && Math.abs(formRect.bottom - footer.getBoundingClientRect().top) <= 1,
        preferredWidth: !wide || box.clientWidth >= 1080 && box.clientWidth <= 1120,
        fullHeight: innerWidth > 768 || box.clientHeight === innerHeight,
        compactControls: inside(byId("compareRevisions")) && inside(byId("compareReference")),
      };
        """,
        width=width,
        height=height,
        mobile=mobile,
    )
    stage_width, stage_height = result.pop("stageSize")
    occupied_height = result.pop("occupiedHeight")
    assert stage_width >= 200, occupied_height
    assert abs(stage_width - stage_height) < 1
    assert result == {
        "aboveFold": True,
        "overflows": [],
        "bodyFits": True,
        "formPlaced": True,
        "preferredWidth": True,
        "fullHeight": True,
        "compactControls": True,
    }


@pytest.mark.browser
@pytest.mark.node
def test_refinement_instruction_enter_shortcuts_respect_multiline_and_ime(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-refinement-keyboard",
        BATCH_REFINEMENT_PROBE
        + r"""
      const requests = [];
      window.__testFetchOverride = (url, options) => {
        if (url === "/api/generate") return Response.json(product(options.body.get("file").name));
        if (url === "/api/refine") {
          const request = JSON.parse(options.body);
          requests.push(request);
          return Response.json(product(`edit-${requests.length}`, "mug.gif", request.parent_id));
        }
        return null;
      };
      await addBatch("mug.gif", "box.gif");
      document.querySelector("#cardGrid [data-compare-entry='refine']").click();
      const instruction = byId("refinementInstruction");
      const title = byId("modalTitle").textContent;
      const press = (key, modifiers) => instruction.dispatchEvent(new KeyboardEvent("keydown",
        { key, ...modifiers, bubbles: true, cancelable: true }));
      const multiline = instruction.tagName === "TEXTAREA" && instruction.required &&
        instruction.maxLength === 2000 && instruction.labels[0]?.textContent === "微调指令";
      instruction.focus();
      instruction.value = "Restore badge";
      const allowsNewline = press("Enter", { shiftKey: true });
      press("Enter", { isComposing: true });
      press("Enter", { keyCode: 229 });
      press("ArrowLeft");
      press("ArrowRight");
      const noPrematureSubmission = requests.length === 0;
      const noImageNavigation = byId("modalTitle").textContent === title;
      const sent = [];
      for (const modifiers of [{}, { ctrlKey: true }, { metaKey: true }]) {
        instruction.value = "Restore badge\nKeep box";
        sent.push(!press("Enter", modifiers));
        await waitFor(() => requests.length === sent.length && !instruction.readOnly);
      }
      return { multiline, allowsNewline, noPrematureSubmission, noImageNavigation, sent,
        instructions: requests.map(({ edit_instruction }) => edit_instruction) };
        """,
        width=1280,
        height=768,
        mobile=False,
    )
    assert result == {
        "multiline": True,
        "allowsNewline": True,
        "noPrematureSubmission": True,
        "noImageNavigation": True,
        "sent": [True, True, True],
        "instructions": ["Restore badge\nKeep box"] * 3,
    }


@pytest.mark.browser
@pytest.mark.node
def test_refinement_parameters_disclose_overrides_and_reset_on_navigation(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-refinement-parameters",
        BATCH_REFINEMENT_PROBE
        + r"""
      const root = product("mug");
      const revision = { ...product("mug-edit", root.id, root.id), quality: "medium" };
      window.__testFetchOverride = (url) => url.startsWith("/api/history") ? Response.json({
        items: [
          { ...revision, orig_name: "mug.gif", revision_count: 2, revisions: [root, revision] },
          { ...product("box"), orig_name: "box.gif" },
        ],
      }) : null;
      byId("tabHistory").click();
      await waitFor(() => document.querySelectorAll("#historyGrid .img-pane-trigger").length === 2);
      const preview = document.querySelector("#historyGrid .img-pane-trigger");
      preview.click();
      const toggle = byId("refinementParametersToggle");
      if (!toggle) return { toggleAvailable: false };
      const model = byId("refinementModel");
      const quality = byId("refinementQuality");
      const submit = byId("submitRefinement");
      const panel = byId(toggle.getAttribute("aria-controls"));
      const expanded = () => toggle.getAttribute("aria-expanded") === "true";
      const modified = () => Array.from(toggle.children).some((element) =>
        element.textContent === "已修改" && element.getBoundingClientRect().width > 0);
      const setValue = (select, value) => {
        select.value = value;
        select.dispatchEvent(new Event("input", { bubbles: true }));
      };
      const initiallyCollapsed = !expanded() && getComputedStyle(quality).visibility === "hidden" &&
        !modified() && model.value === revision.model && quality.value === revision.quality;
      toggle.click();
      const expandedInline = expanded() && panel.contains(model) && panel.contains(quality) &&
        toggle.parentElement === submit.parentElement && getComputedStyle(quality).visibility === "visible";
      setValue(quality, "low");
      toggle.click();
      const marksCollapsedOverride = !expanded() && modified();
      toggle.click();
      setValue(quality, revision.quality);
      const inheritedUnmarked = !modified();
      setValue(model, "gpt-image-2.5-sunburst");
      const marksModelOverride = modified();
      byId("compareRevisionStrip").querySelector("button").click();
      const resetsOnRevision = !expanded() && !modified() && model.value === root.model &&
        quality.value === root.quality;
      toggle.click();
      byId("modalNextBtn").click();
      const collapsesOnNavigation = !expanded();
      toggle.click();
      byId("closeModalBtn").click();
      const collapsesOnClose = !expanded();
      preview.click();
      return { aboveFold: toggle.getBoundingClientRect().bottom <= innerHeight,
        initiallyCollapsed, expandedInline, marksCollapsedOverride, inheritedUnmarked,
        marksModelOverride, resetsOnRevision, collapsesOnNavigation, collapsesOnClose };
        """,
        width=1280,
        height=768,
        mobile=False,
    )
    assert result == {
        "aboveFold": True,
        "initiallyCollapsed": True,
        "expandedInline": True,
        "marksCollapsedOverride": True,
        "inheritedUnmarked": True,
        "marksModelOverride": True,
        "resetsOnRevision": True,
        "collapsesOnNavigation": True,
        "collapsesOnClose": True,
    }


@pytest.mark.browser
@pytest.mark.node
@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
def test_compare_entry_focus_follows_batch_and_history_intent(
    tmp_path: Path, mobile: bool
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-compare-entry-focus",
        BATCH_REFINEMENT_PROBE
        + r"""
      const mug = { ...product("mug.gif"), orig_name: "mug.gif" };
      const legacy = { ...product("legacy.gif"), orig_name: "legacy.gif", source_url: undefined };
      window.__testFetchOverride = (url) => {
        if (url === "/api/generate") return Response.json(mug);
        if (url.startsWith("/api/history")) return Response.json({ items: [mug, legacy] });
        return null;
      };
      const exerciseEntries = async (entries) => {
        const results = [];
        for (const entry of entries) {
          document.activeElement.blur();
          entry.click();
          await new Promise((resolve) => requestAnimationFrame(resolve));
          const initialFocus = document.activeElement.id;
          byId("closeModalBtn").click();
          results.push([entry.dataset.compareEntry, initialFocus, document.activeElement === entry]);
        }
        return results;
      };
      await addBatch("mug.gif");
      const batch = await exerciseEntries(document.querySelectorAll("#cardGrid [data-compare-entry]"));
      byId("tabHistory").click();
      await waitFor(() => document.querySelectorAll("#historyGrid .history-card").length === 2);
      const cards = [...document.querySelectorAll("#historyGrid .history-card")];
      const visibleEntries = (card) => [...card.querySelectorAll("[data-compare-entry]")]
        .filter((entry) => entry.getBoundingClientRect().width > 0);
      const historyActions = cards.map((card) => visibleEntries(card)
        .filter((entry) => !entry.matches(".img-pane-trigger"))
        .map((entry) => entry.textContent.trim()));
      const history = await exerciseEntries(cards.flatMap(visibleEntries));
      const twoColumns = cards[0].offsetTop === cards[1].offsetTop &&
        cards[0].offsetLeft < cards[1].offsetLeft;
      return { batch, historyActions, history, twoColumns };
        """,
        width=390 if mobile else 1280,
        height=844 if mobile else 768,
        mobile=mobile,
    )
    inspect_image = ["image", "closeModalBtn", True]
    inspect_button = ["compare", "closeModalBtn", True]
    refine_button = ["refine", "refinementInstruction", True]
    assert result["batch"] == [inspect_image, inspect_button, refine_button]
    if mobile:
        assert result["historyActions"] == [[], []]
        assert result["history"] == [inspect_image, inspect_image]
        assert result["twoColumns"]
    else:
        assert result["historyActions"] == [["对比", "微调"], ["质检大图", "微调"]]
        assert result["history"] == [inspect_image, inspect_button, refine_button] * 2


@pytest.mark.browser
@pytest.mark.node
def test_batch_compare_opens_refinement_and_switches_branched_revisions(
    tmp_path: Path,
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-revisions",
        BATCH_REFINEMENT_PROBE
        + r"""
      const requests = [];
      const historyRequests = [];
      window.__testFetchOverride = (url, options) => {
        if (url === "/api/generate") return Response.json(product("root"));
        if (url === "/api/refine") {
          const request = JSON.parse(options.body);
          requests.push({ ...request, method: options.method });
          return Response.json(product(`edit-${requests.length}`, "root", request.parent_id,
            request.edit_instruction));
        }
        if (url.startsWith("/api/history")) {
          return new Promise((resolve) => { historyRequests.push(resolve); });
        }
        return null;
      };
      let copied;
      Object.defineProperty(navigator, "clipboard", {
        value: { async writeText(value) { copied = value; } },
      });
      await addBatch("mug.gif");
      const quickEntry = Array.from(document.querySelectorAll("#cardGrid button"))
        .find((button) => button.textContent.trim() === "微调");
      quickEntry.focus();
      quickEntry.click();
      const form = byId("compareRefinementForm");
      const instruction = byId("refinementInstruction");
      const model = byId("refinementModel");
      const quality = byId("refinementQuality");
      const strip = byId("compareRevisionStrip");
      const selected = () => strip.querySelector('[aria-pressed="true"]')?.textContent;
      const inherited = [model.value, quality.value];
      const source = byId("modalOrigImg").src;
      instruction.value = " Restore badge ";
      model.value = "gpt-image-2.5-sunburst";
      quality.value = "low";
      form.requestSubmit();
      await waitFor(() => selected() === "v2");
      strip.querySelector("button").click();
      const switchedDownload = byId("modalDownloadLink").href;
      instruction.value = "Keep box";
      form.requestSubmit();
      await waitFor(() => selected() === "v3");
      const sourceByDefault = byId("modalOrigImg").src === source;
      byId("compareParentReference").click();
      const comparesActualParent = byId("modalOrigImg").src === `${pixel}#root`;
      byId("compareSourceReference").click();
      const backToSource = byId("modalOrigImg").src === source;
      const viewer = byId("modalPromptViewer");
      const collapsed = !viewer.open;
      viewer.querySelector("summary").click();
      const fullViewer = byId("modalFullPromptViewer");
      const fullPromptCollapsed = !fullViewer.hidden && !fullViewer.open;
      byId("modalCopyEditInstructionBtn").click();
      await waitFor(() => copied === "Keep box");
      const copiedInstruction = copied;
      fullViewer.querySelector("summary").click();
      byId("modalCopyFullPromptBtn").click();
      await waitFor(() => copied !== copiedInstruction);
      await waitFor(() => historyRequests.length === 2);
      historyRequests[1](Response.json({ items: [{ ...product("edit-2"), orig_name: "最新版本" }] }));
      await waitFor(() => byId("historyGrid").textContent.includes("最新版本"));
      historyRequests[0](Response.json({ items: [{ ...product("edit-1"), orig_name: "较早版本" }] }));
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const historyShowsLatestRefresh = byId("historyGrid").textContent.includes("最新版本");
      const cardDownload = document.querySelector("#cardGrid a[download]");
      const editInstruction = byId("modalEditInstructionText").textContent;
      byId("closeModalBtn").click();
      return {
        requests, inherited, switchedDownload, sourceByDefault, comparesActualParent, backToSource,
        collapsed, fullPromptCollapsed, copiedInstruction, copied, historyShowsLatestRefresh, versions: Array.from(strip.querySelectorAll("button"),
          (button) => button.textContent), origin: byId("compareRevisionOrigin").textContent,
        instruction: editInstruction,
        cardDownload: [cardDownload.href, cardDownload.download],
        restoredFocus: document.activeElement.textContent.trim() === "微调",
      };
        """,
        width=1280,
        height=900,
        mobile=False,
    )
    assert result == {
        "requests": [
            {
                "method": "POST",
                "parent_id": "root",
                "edit_instruction": "Restore badge",
                "model": "gpt-image-2.5-sunburst",
                "quality": "low",
            },
            {
                "method": "POST",
                "parent_id": "root",
                "edit_instruction": "Keep box",
                "model": "gpt-image-2.6-sunburst",
                "quality": "high",
            },
        ],
        "inherited": ["gpt-image-2.6-sunburst", "high"],
        "switchedDownload": "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7#root",
        "sourceByDefault": True,
        "comparesActualParent": True,
        "backToSource": True,
        "collapsed": True,
        "fullPromptCollapsed": True,
        "copiedInstruction": "Keep box",
        "copied": "Full prompt\nexact  spacing <b>badge</b>",
        "historyShowsLatestRefresh": True,
        "versions": ["v1", "v2", "v3"],
        "origin": "基于 v1 微调",
        "instruction": "Keep box",
        "cardDownload": [
            "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7#edit-2",
            "product_white.png",
        ],
        "restoredFocus": True,
    }


@pytest.mark.browser
@pytest.mark.node
@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
def test_batch_refinements_run_in_background_with_retry_and_no_overflow(
    tmp_path: Path, mobile: bool
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-refinement-background",
        BATCH_REFINEMENT_PROBE
        + r"""
      const pending = [];
      window.__testFetchOverride = (url, options) => {
        if (url === "/api/generate") return Response.json(product(options.body.get("file").name));
        if (url === "/api/refine") return new Promise((resolve) => {
          pending.push({ request: JSON.parse(options.body), resolve });
        });
        return null;
      };
      await addBatch("mug.gif", "box.gif");
      const cards = () => [...document.querySelectorAll("#cardGrid .item-card")];
      const form = byId("compareRefinementForm");
      const instruction = byId("refinementInstruction");
      const model = byId("refinementModel");
      const quality = byId("refinementQuality");
      const submit = byId("submitRefinement");
      const modal = byId("compareModal");
      const focusEntry = (index) => {
        const trigger = cards()[index].querySelector(".img-pane-trigger");
        trigger.focus();
        trigger.click();
      };
      const escapeModal = () =>
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      focusEntry(0);
      instruction.focus();
      const arrow = new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true });
      instruction.dispatchEvent(arrow);
      const editingKeepsNativeArrows = !arrow.defaultPrevented &&
        byId("modalTitle").textContent.startsWith("mug.gif");
      instruction.value = "恢复标签";
      model.value = "gpt-image-2.5-sunburst";
      quality.value = "low";
      form.requestSubmit();
      await waitFor(() => pending.length === 1);
      const visiblyBusy = submit.disabled && !byId("refinementStatus").hidden;
      form.requestSubmit();
      escapeModal();
      const closesAndUnlocks = !modal.classList.contains("open") &&
        !document.body.classList.contains("overlay-open");
      focusEntry(0);
      const stillBusy = submit.disabled;
      escapeModal();
      focusEntry(1);
      instruction.value = "修复边缘";
      form.requestSubmit();
      await waitFor(() => pending.length === 2);
      pending[0].resolve(Response.json({ detail: "暂时失败" }, { status: 429 }));
      await waitFor(() => byId("toastText").textContent.includes("微调失败"));
      const backgroundFailureKeepsOtherModal = byId("modalTitle").textContent.startsWith("box.gif")
        && submit.disabled && instruction.value === "修复边缘";
      escapeModal();
      pending[1].resolve(Response.json(product("box-edit", "box.gif", "box.gif", "修复边缘")));
      await waitFor(() => cards()[1].querySelector("a[download]").href.endsWith("#box-edit"));
      const backgroundSuccessKeepsFocus = document.activeElement === cards()[1].querySelector(".img-pane-trigger");
      focusEntry(0);
      const retryPreserved = [
        instruction.value, model.value, quality.value, submit.textContent,
        byId("modalResultImg").src.split("#").at(-1),
      ];
      submit.click();
      await waitFor(() => pending.length === 3);
      pending[2].resolve(Response.json({
        ...product("mug-edit", "mug.gif", "mug.gif", "恢复标签"),
        prompt: "Long unbroken prompt ".repeat(12) + "包装".repeat(200),
      }));
      await waitFor(() => byId("modalResultImg").src.endsWith("#mug-edit"));
      const body = modal.querySelector(".modal-body");
      byId("modalPromptViewer").open = true;
      const measured = [document.documentElement, body, form, byId("compareRevisionStrip"),
        ...form.querySelectorAll(":scope > :not(.sr-only)")];
      const overflows = measured
        .filter((element) => element.clientWidth && element.scrollWidth > element.clientWidth + 1)
        .map((element) => element.id || element.className || element.tagName);
      const formControlsVisible = [instruction, model, quality, submit].every((element) => {
        const rect = element.getBoundingClientRect();
        const formRect = form.getBoundingClientRect();
        return rect.width > 0 && rect.left >= formRect.left && rect.right <= formRect.right;
      });
      return {
        visiblyBusy, closesAndUnlocks, stillBusy, backgroundFailureKeepsOtherModal, editingKeepsNativeArrows,
        backgroundSuccessKeepsFocus, retryPreserved, overflows, formControlsVisible,
        requests: pending.map(({ request }) => request),
      };
        """,
        width=360 if mobile else 1280,
        height=740 if mobile else 900,
        mobile=mobile,
    )
    assert result["visiblyBusy"]
    assert result["closesAndUnlocks"]
    assert result["stillBusy"]
    assert result["backgroundFailureKeepsOtherModal"]
    assert result["editingKeepsNativeArrows"]
    assert result["backgroundSuccessKeepsFocus"]
    assert result["retryPreserved"] == [
        "恢复标签",
        "gpt-image-2.5-sunburst",
        "low",
        "重试微调",
        "mug.gif",
    ]
    assert result["requests"] == [
        {
            "parent_id": "mug.gif",
            "edit_instruction": "恢复标签",
            "model": "gpt-image-2.5-sunburst",
            "quality": "low",
        },
        {
            "parent_id": "box.gif",
            "edit_instruction": "修复边缘",
            "model": "gpt-image-2.6-sunburst",
            "quality": "high",
        },
        {
            "parent_id": "mug.gif",
            "edit_instruction": "恢复标签",
            "model": "gpt-image-2.5-sunburst",
            "quality": "low",
        },
    ]
    assert result["overflows"] == []
    assert result["formControlsVisible"]


@pytest.mark.browser
@pytest.mark.node
def test_reopening_batch_retry_keeps_the_active_export_revision(tmp_path: Path) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-batch-reopen-retry",
        BATCH_REFINEMENT_PROBE
        + r"""
      const root = product("mug.gif");
      const newer = product("mug-edit", root.id, root.id);
      let failRefinement;
      window.__testFetchOverride = (url) => {
        if (url === "/api/generate") return Response.json(root);
        if (url.startsWith("/api/history")) {
          return Response.json({ items: [{ ...newer, revisions: [root, newer] }] });
        }
        if (url === "/api/refine") return new Promise((resolve) => { failRefinement = resolve; });
        return null;
      };
      await addBatch("mug.gif");
      byId("tabHistory").click();
      await waitFor(() => document.querySelector("#historyGrid .history-card"));
      byId("tabBatch").click();
      const open = () => document.querySelector("#cardGrid .img-pane-trigger").click();
      const cardExport = () => document.querySelector("#cardGrid a[download]").href;
      const version = (id) => byId("compareRevisionStrip").querySelector(`[data-revision-id="${id}"]`);
      const instruction = byId("refinementInstruction");
      const submit = byId("submitRefinement");
      open();
      instruction.value = "Restore badge";
      submit.click();
      await waitFor(() => failRefinement);
      version(newer.id).click();
      failRefinement(Response.json({ detail: "Try again" }, { status: 409 }));
      await waitFor(() => !submit.disabled);
      byId("closeModalBtn").click();
      open();
      const restoredRetry = version(root.id).getAttribute("aria-pressed") === "true" &&
        instruction.value === "Restore badge" && submit.textContent === "重试微调";
      const exportDuringRetry = cardExport();
      version(newer.id).click();
      const selectingActiveStillChangesPreview = version(newer.id).getAttribute("aria-pressed") === "true";
      byId("closeModalBtn").click();
      return { restoredRetry, exportDuringRetry, selectingActiveStillChangesPreview, after: cardExport(), expected: newer.url };
        """,
    )
    assert result["restoredRetry"]
    assert result["selectingActiveStillChangesPreview"]
    assert result["exportDuringRetry"] == result["after"] == result["expected"]


@pytest.mark.browser
@pytest.mark.node
@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
def test_history_refinement_refreshes_lineages_and_isolates_batch_export(
    tmp_path: Path, mobile: bool
) -> None:
    chrome_bin = _find_chrome_binary()
    if chrome_bin is None or shutil.which("node") is None:
        pytest.skip("Headless Chrome or Node.js not available in this environment")

    result = _run_chrome_probe(
        chrome_bin,
        STATIC_DIR,
        _make_mock_config(),
        tmp_path / "chrome-history-revisions",
        BATCH_REFINEMENT_PROBE
        + r"""
      const root = product("mug.gif");
      const prior = product("mug-edit", root.id, root.id, "Restore badge");
      const legacy = { ...product("legacy"), root_id: "legacy", source_url: undefined };
      const lineage = (orig_name, ...revisions) => ({
        ...revisions.at(-1), orig_name, revision_count: revisions.length,
        revisions: revisions.map((entry, index) => ({ ...entry, version: index + 1 })),
      });
      const pending = [];
      const zipRequests = [];
      const historyRefreshes = [];
      let historyReads = 0;
      window.__testFetchOverride = (url, options) => {
        if (url === "/api/generate") {
          const file = options.body.get("file");
          return Response.json(file.name === root.id ? root : product(file.name));
        }
        if (url.startsWith("/api/history")) {
          historyReads++;
          if (historyReads > 1) return new Promise((resolve) => historyRefreshes.push(resolve));
          return Response.json({ items: [lineage("mug.gif", root, prior), lineage("legacy.jpg", legacy)] });
        }
        if (url === "/api/refine") return new Promise((resolve) => {
          pending.push({ request: JSON.parse(options.body), resolve });
        });
        if (url === "/api/download-zip") {
          zipRequests.push(JSON.parse(options.body).filenames);
          return new Response("zip");
        }
        return null;
      };
      await addBatch("mug.gif", "box.gif");
      byId("tabHistory").click();
      const cards = () => Array.from(byId("historyGrid").querySelectorAll(".history-card"));
      const open = (name) => {
        const entry = cards().find((card) => card.textContent.includes(name)).querySelector(".img-pane-trigger");
        entry.focus();
        entry.click();
      };
      await waitFor(() => cards().length === 2);
      const badge = cards()[0].querySelector(".badge-running");
      const initialBadgeVisible = badge?.textContent === "2 版" && badge.getBoundingClientRect().width > 0;
      open("mug.gif");
      const strip = byId("compareRevisionStrip");
      const activeVersion = () => strip.querySelector('[aria-pressed="true"]')?.textContent;
      const startsAtLatest = activeVersion() === "v2" && byId("modalResultImg").src === prior.url;
      const sourceByDefault = byId("modalOrigImg").src === root.source_url;
      byId("compareParentReference").click();
      const comparesParent = byId("modalOrigImg").src === root.url;
      byId("compareSourceReference").click();
      const switchesBackToSource = byId("modalOrigImg").src === root.source_url;
      strip.querySelector("button").click();
      const form = byId("compareRefinementForm");
      const instruction = byId("refinementInstruction");
      const model = byId("refinementModel");
      const quality = byId("refinementQuality");
      const submit = byId("submitRefinement");
      instruction.value = "Keep box";
      model.value = "gpt-image-2.5-sunburst";
      quality.value = "low";
      form.requestSubmit();
      await waitFor(() => pending.length === 1);
      byId("closeModalBtn").click();
      byId("tabBatch").click();
      document.querySelector("#cardGrid [data-compare-entry='refine']").click();
      const sharedGuard = submit.disabled && !byId("refinementStatus").hidden;
      const revisionZipHiddenInBatch = byId("modalRevisionZipBtn").getBoundingClientRect().width === 0;
      byId("closeModalBtn").click();
      byId("tabHistory").click();
      open("mug.gif");
      pending[0].resolve(Response.json({ detail: "Already refining" }, { status: 409 }));
      await waitFor(() => !submit.disabled);
      const failureKeepsSelection = activeVersion() === "v2";
      byId("closeModalBtn").click();
      open("mug.gif");
      const restoresRetry = () => activeVersion() === "v1" &&
        instruction.value === "Keep box" && model.value === "gpt-image-2.5-sunburst" &&
        quality.value === "low" && submit.textContent === "重试微调" &&
        byId("refinementStatus").textContent.includes("Already refining") &&
        byId("refinementParametersToggle").getAttribute("aria-expanded") === "false" &&
        !byId("refinementParametersModified").hidden;
      const preservesDraft = restoresRetry();
      strip.querySelectorAll("button")[1].click();
      const switchedUsesDefaults = activeVersion() === "v2" && instruction.value === "" &&
        model.value === prior.model && quality.value === prior.quality &&
        submit.textContent === "开始微调";
      strip.querySelector("button").click();
      const switchingBackRestoresRetry = restoresRetry();
      submit.click();
      await waitFor(() => pending.length === 2);
      const fresh = product("mug-new", root.id, root.id, "Keep box");
      pending[1].resolve(Response.json(fresh));
      await waitFor(() => activeVersion() === "v3" && cards()[0].textContent.includes("3 版"));
      const download = byId("modalDownloadLink");
      const cleanDownload = download.href === fresh.url && download.download === "product_white.png";
      await waitFor(() => historyRefreshes.length === 2);
      const external = { ...product("mug-external", root.id, prior.id), created_at: prior.created_at + 0.5 };
      const legacyLatest = { ...legacy, created_at: fresh.created_at + 0.5 };
      historyRefreshes[1](Response.json({
        items: [lineage("legacy.jpg", legacyLatest), lineage("mug.gif", root, prior, external, fresh)],
      }));
      await waitFor(() => cards()[1].textContent.includes("4 版"));
      const refreshKeepsSelection = activeVersion() === "v4" && download.href === fresh.url;
      const navigationUpdated = !byId("modalPrevBtn").disabled && byId("modalNextBtn").disabled;
      strip.querySelector("button").click();
      byId("modalRevisionZipBtn").click();
      await waitFor(() => zipRequests.length === 1);
      const overflows = [document.documentElement, byId("historyGrid"),
        document.querySelector("#compareModal .modal-body"),
        document.querySelector("#compareModal .modal-foot-row"), form, strip]
        .filter((element) => element.scrollWidth > element.clientWidth + 1)
        .map((element) => element.id || element.className);
      byId("closeModalBtn").click();
      const focusRestored = document.activeElement.closest(".history-card") === cards()[1];
      open("legacy.jpg");
      const legacyNotice = !byId("refinementSourceNotice").hidden &&
        byId("refinementSourceNotice").textContent.includes("仅参考当前成品图");
      const legacySingleImage = byId("compareSlider").hidden &&
        byId("compareReference").hidden && byId("compareSourceReference").disabled;
      instruction.value = "Soften shadow";
      form.requestSubmit();
      await waitFor(() => pending.length === 3);
      const legacyEdit = { ...product("legacy-edit", legacy.id, legacy.id), source_url: undefined };
      pending[2].resolve(Response.json(legacyEdit));
      await waitFor(() => activeVersion() === "v2");
      const legacyDefaultsToParent = byId("modalOrigImg").src === legacy.url &&
        byId("compareSourceReference").disabled;
      byId("modalNextBtn").click();
      const navigationTracksReordering = byId("modalResultImg").src === fresh.url;
      byId("closeModalBtn").click();
      byId("historyZipBtn").click();
      await waitFor(() => zipRequests.length === 2);
      byId("tabBatch").click();
      const batchDownloads = Array.from(document.querySelectorAll("#cardGrid a[download]"),
        (link) => [link.href.split("#").at(-1), link.download]);
      document.querySelector("#cardGrid [data-compare-entry='refine']").click();
      const batchRevisions = Array.from(strip.querySelectorAll("button"), (button) =>
        [button.dataset.revisionId, button.textContent, button.getAttribute("aria-pressed")]);
      byId("closeModalBtn").click();
      const batchZip = [byId("mobileBatchExportBtn"), byId("batchExportBtn")]
        .find((button) => button.getBoundingClientRect().width > 0);
      batchZip.click();
      await waitFor(() => zipRequests.length === 3);
      return { initialBadgeVisible, startsAtLatest, sourceByDefault, comparesParent, switchesBackToSource,
        sharedGuard, revisionZipHiddenInBatch, failureKeepsSelection, preservesDraft,
        switchedUsesDefaults, switchingBackRestoresRetry, cleanDownload, refreshKeepsSelection,
        navigationUpdated, overflows,
        focusRestored, legacyNotice, legacySingleImage,
        legacyDefaultsToParent, navigationTracksReordering, batchDownloads, batchRevisions, zipRequests,
        retriedSameRequest: JSON.stringify(pending[0].request) === JSON.stringify(pending[1].request),
        parents: pending.map(({ request }) => request.parent_id),
      };
        """,
        width=360 if mobile else 1280,
        height=740 if mobile else 900,
        mobile=mobile,
    )
    assert result == {
        "initialBadgeVisible": True,
        "startsAtLatest": True,
        "sourceByDefault": True,
        "comparesParent": True,
        "switchesBackToSource": True,
        "sharedGuard": True,
        "revisionZipHiddenInBatch": True,
        "failureKeepsSelection": True,
        "preservesDraft": True,
        "switchedUsesDefaults": True,
        "switchingBackRestoresRetry": True,
        "cleanDownload": True,
        "refreshKeepsSelection": True,
        "navigationUpdated": True,
        "overflows": [],
        "focusRestored": True,
        "legacyNotice": True,
        "legacySingleImage": True,
        "legacyDefaultsToParent": True,
        "navigationTracksReordering": True,
        "batchDownloads": [
            ["mug-new", "product_white.png"],
            ["box.gif", "product_white.png"],
        ],
        "batchRevisions": [
            ["mug.gif", "v1", "false"],
            ["mug-edit", "v2", "false"],
            ["mug-external", "v3", "false"],
            ["mug-new", "v4", "true"],
        ],
        "retriedSameRequest": True,
        "zipRequests": [
            ["mug.gif_product_white.png"],
            ["legacy-edit_product_white.png", "mug-new_product_white.png"],
            ["mug-new_product_white.png", "box.gif_product_white.png"],
        ],
        "parents": ["mug.gif", "mug.gif", "legacy"],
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
            { ...base, id: "retained", orig_name: "手机.heic", source_url: sourceUrl, prompt },
            { ...base, id: "deleted", orig_name: "源图已删除.png", prompt: "保留标签" },
            { ...base, id: "legacy", orig_name: "旧记录.jpg" },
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
