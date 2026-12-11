from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from product_studio.app import STATIC_DIR
from product_studio.balance import BalanceConfig


class _IdOrderParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, str, dict[str, str | None]]] = []
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    @property
    def elements_by_id(self) -> dict[str, tuple[str, dict[str, str | None]]]:
        return {elem_id: (tag, attrs) for elem_id, tag, attrs in self.elements}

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


def test_static_frontend_modules_are_served_and_legacy_helper_removed(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, parser = _parse_index_html(ui_client, auth_headers)
    script_srcs = [
        attrs.get("src")
        for tag, attrs in parser.tags
        if tag == "script" and attrs.get("src")
    ]
    assert script_srcs == [
        "/static/batch_controller.js",
        "/static/overlay_stack.js",
        "/static/studio.js",
    ]

    for path in script_srcs:
        assert path is not None
        resp = ui_client.get(path, headers=auth_headers)
        assert resp.status_code == 200

    legacy_resp = ui_client.get("/static/ui_logic.js", headers=auth_headers)
    assert legacy_resp.status_code == 404
    assert not (STATIC_DIR / "ui_logic.js").exists()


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


def test_removes_developer_noise_and_keeps_neutral_markup(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html = _fetch_index_html(ui_client, auth_headers)
    assert "Cloudflare AI Gateway" not in html
    assert "CF 网关已就绪" not in html
    assert "累计 Tokens" not in html
    assert "预处理：" not in html
    assert '<option value="low">low（快速省钱）</option>' in html
    assert '<option value="medium" selected>medium（主力推荐）</option>' in html
    assert '<option value="high">high（最高细节）</option>' in html
    assert "$0.015" not in html
    assert "$0.04" not in html
    assert "$0.12" not in html
    assert '<option value="native">原图比例（模型原生）</option>' in html
    assert "1024×1024（模型原生）" not in html


def test_progressive_prompt_disclosure_and_responsive_shell_markup(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, parser = _parse_index_html(ui_client, auth_headers)
    by_id = parser.elements_by_id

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
    assert "hidden" in by_id["promptModifiedBadge"][1]
    assert "promptCharCount" not in by_id
    assert "maxlength" not in by_id["promptInput"][1]
    assert "promptCharCount" not in (STATIC_DIR / "studio.js").read_text(
        encoding="utf-8"
    )
    assert ".prompt-char-count" not in (STATIC_DIR / "studio.css").read_text(
        encoding="utf-8"
    )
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
    assert (
        '<span class="prompt-summary-preset" id="promptSummaryPreset">速卖通白底主图</span>'
        in html
    )
    assert "速卖通白底主图（推荐）" not in html


def test_edit_instruction_has_a_hidden_length_warning(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, parser = _parse_index_html(ui_client, auth_headers)
    by_id = parser.elements_by_id
    tag, instruction = by_id["refinementInstruction"]
    assert tag == "textarea"
    assert instruction["maxlength"] == "2000"
    assert "required" in instruction
    warning_id = "editInstructionLengthWarning"
    assert instruction.get("aria-describedby") == warning_id
    assert "hidden" in by_id[warning_id][1]
    ids = list(by_id)
    assert ids[ids.index("refinementInstruction") + 1] == warning_id

    script = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    assert 'compareForm.addEventListener("input", renderRefinementStatus);' in script
    assert f'document.getElementById("{warning_id}")' in script
    assert re.search(
        r"\.value = edit_instruction;[^}]*renderRefinementStatus\(\)", script
    )


def test_compare_prompt_viewer_separates_edit_instruction_and_collapsible_full_prompt(
    ui_client: TestClient, auth_headers: dict[str, str]
) -> None:
    html, parser = _parse_index_html(ui_client, auth_headers)
    by_id = parser.elements_by_id
    ids = list(by_id)

    for required_id in (
        "modalPromptViewer",
        "modalEditInstruction",
        "modalEditInstructionText",
        "modalCopyEditInstructionBtn",
        "modalInitialPrompt",
        "modalPromptText",
        "modalCopyPromptBtn",
        "modalFullPromptViewer",
        "modalFullPromptText",
        "modalCopyFullPromptBtn",
    ):
        assert required_id in by_id, f"Missing element #{required_id}"

    assert by_id["modalFullPromptViewer"][0] == "details"
    assert "hidden" in by_id["modalFullPromptViewer"][1]
    assert "open" not in by_id["modalFullPromptViewer"][1]
    assert ids.index("modalEditInstruction") < ids.index("modalCopyEditInstructionBtn")
    assert ids.index("modalCopyEditInstructionBtn") < ids.index("modalFullPromptViewer")
    assert ids.index("modalFullPromptViewer") < ids.index("modalFullPromptText")
    assert ids.index("modalFullPromptText") < ids.index("modalCopyFullPromptBtn")
    assert "复制微调指令" in html
    assert "查看发给模型的完整提示词" in html
    assert "复制完整提示词" in html

    script = (STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    assert "BatchController.computeComparePromptState" in script
    assert 'document.getElementById("modalFullPromptViewer")' in script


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
    assert "包装盒" in preset["description"]
    assert "RB UNIT" in preset["description"]
    prompt = preset["prompt"].lower()

    assert "isolate" in prompt
    assert "product subject" in prompt
    assert "retail packaging" in prompt
    assert "printed cover illustrations" in prompt
    assert "interior holes" in prompt
    assert "cutouts" in prompt
    assert "app ui overlays" in prompt
    assert "rb unit" in prompt
    assert "condition, edition, refurbishment, and specification badges" in prompt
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


def test_user_facing_static_copy_avoids_deprecated_glossary_synonyms() -> None:
    for filename in (
        "index.html",
        "batch_controller.js",
        "overlay_stack.js",
        "studio.js",
    ):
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
    for filename in ("batch_controller.js", "overlay_stack.js", "studio.js"):
        script_path = STATIC_DIR / filename
        completed = subprocess.run(
            ["node", "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, f"{filename} syntax error: {completed.stderr}"
