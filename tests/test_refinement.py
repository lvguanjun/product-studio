from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import ClientFactory, FakeUpstreamTransport, UpstreamOutcome
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from product_studio.app import create_app
from product_studio.balance import BalanceConfig
from product_studio.generation import (
    UpstreamImageEditRequest,
    UpstreamImageEditResponse,
    UpstreamTimeoutError,
)
from product_studio.upstream_gate import UpstreamGate, UpstreamGateConfig


def _cropped_product_png(color: str = "navy") -> bytes:
    image = Image.new("RGB", (160, 100), "white")
    ImageDraw.Draw(image).rectangle((0, 20, 100, 80), fill=color)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _generate(
    client: TestClient, headers: dict[str, str], **settings: str
) -> dict[str, Any]:
    response = client.post(
        "/api/generate",
        headers=headers,
        files={"file": ("Widget Box.png", _cropped_product_png(), "image/png")},
        data={"prompt": "  Preserve the studio lighting.  ", **settings},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _refine(
    client: TestClient,
    headers: dict[str, str],
    parent_id: str,
    edit_instruction: str,
    **overrides: str,
) -> dict[str, Any]:
    response = client.post(
        "/api/refine",
        headers=headers,
        json={
            "parent_id": parent_id,
            "edit_instruction": edit_instruction,
            **overrides,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_generation_retains_private_raw_png_and_export_settings(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    upstream_png = _cropped_product_png()
    fake_upstream_transport.set_image_response(upstream_png)
    client = make_client()

    root = _generate(client, api_env, export_size="800x800", export_format="webp")

    stored = json.loads((tmp_path / f"{root['id']}.json").read_text())
    assert isinstance(root["created_at"], int)
    assert stored["root_id"] == root["id"]
    assert stored["parent_id"] is None
    assert stored["export_size"] == "800x800"
    assert stored["export_format"] == "webp"
    raw_filename = f"{root['id']}.png"
    assert (tmp_path / ".raw" / raw_filename).read_bytes() == upstream_png
    assert root["output_size"] == "800x800"
    assert client.get(root["url"], headers=api_env).content != upstream_png
    for filename in (f".raw/{raw_filename}", raw_filename):
        assert (
            client.get(f"/api/outputs/{filename}", headers=api_env).status_code == 404
        )
    response = client.post(
        "/api/download-zip",
        headers=api_env,
        json={"filenames": [f".raw/{raw_filename}", raw_filename]},
    )
    assert response.status_code == 404


@pytest.mark.parametrize("retain_raw", [True, False])
@pytest.mark.anyio
async def test_refinement_resolves_and_reads_images_off_the_event_loop(
    retain_raw: bool,
    tmp_path: Path,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    app = create_app(
        output_dir=tmp_path, upstream_transport=fake_upstream_transport, load_env=False
    )
    event_loop_thread = threading.get_ident()
    resolved: dict[Path, set[int]] = {}
    read: dict[Path, set[int]] = {}
    resolve_path = Path.resolve
    read_bytes = Path.read_bytes

    def record_resolve(path: Path, strict: bool = False) -> Path:
        if path.is_relative_to(tmp_path):
            resolved.setdefault(path, set()).add(threading.get_ident())
        return resolve_path(path, strict=strict)

    def record_read(path: Path) -> bytes:
        if path.is_relative_to(tmp_path):
            read.setdefault(path, set()).add(threading.get_ident())
        return read_bytes(path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=api_env
    ) as client:
        generated = await client.post(
            "/api/generate",
            files={"file": ("box.png", _cropped_product_png(), "image/png")},
            data={"prompt": "white background", "export_size": "native"},
        )
        assert generated.status_code == 200, generated.text
        revision = generated.json()
        exported = tmp_path / revision["filename"]
        raw = tmp_path / ".raw" / f"{revision['id']}.png"
        source = tmp_path / ".sources" / f"{revision['source_id']}.jpg"
        if not retain_raw:
            raw.unlink()
        monkeypatch.setattr(Path, "resolve", record_resolve)
        monkeypatch.setattr(Path, "read_bytes", record_read)
        refined = await client.post(
            "/api/refine",
            json={"parent_id": revision["id"], "edit_instruction": "Fix the shadow"},
        )

    assert refined.status_code == 200, refined.text
    parent = raw if retain_raw else exported
    for path in {exported, parent, source}:
        assert path in resolved
        assert event_loop_thread not in resolved[path], path
    for path in (parent, source):
        assert path in read
        assert event_loop_thread not in read[path], path


def test_refinement_uses_the_raw_parent_and_retained_source_image(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    parent_raw = _cropped_product_png()
    fake_upstream_transport.set_image_response(parent_raw)
    client = make_client()
    root = _generate(
        client, api_env, quality="low", export_size="800x800", export_format="webp"
    )
    parent_export = client.get(root["url"], headers=api_env).content
    source = client.get(root["source_url"], headers=api_env).content
    revision_raw = _cropped_product_png("green")
    fake_upstream_transport.set_image_response(revision_raw)

    revision = _refine(client, api_env, root["id"], "   Restore the box edge.  ")

    submitted = fake_upstream_transport.requests[-1]
    assert [image.image_bytes for image in submitted.images] == [parent_raw, source]
    assert [image.mime_type for image in submitted.images] == [
        "image/png",
        "image/jpeg",
    ]
    assert submitted.size == "auto"
    assert submitted.output_format == "png"
    assert (submitted.model, submitted.quality) == (root["model"], "low")
    assert submitted.prompt == (
        "Image 1 is the current Product Image Revision to edit. Preserve its "
        "unaffected regions, lighting, framing, and already-corrected areas. "
        "Image 2 is the original Source Image. Consult it only to restore lost "
        "or degraded details, packaging edges, badges, logos, or authentic text.\n\n"
        "Current Edit Instruction (highest priority):\n"
        "Restore the box edge.\n\n"
        "Guardrails (yield to the current Edit Instruction on conflict): preserve "
        "packaging and badges, never outpaint cropped edges, and do not invent or "
        "rewrite authentic text."
    )
    assert root["prompt"] not in submitted.prompt

    assert revision["id"] != root["id"]
    assert revision["root_id"] == revision["parent_id"] == root["id"]
    assert revision["edit_instruction"] == "Restore the box edge."
    assert revision["prompt"] == submitted.prompt
    assert revision["source_id"] == root["source_id"]
    assert revision["export_size"] == revision["output_size"] == "800x800"
    assert revision["export_format"] == "webp"
    assert revision["export_filename"] == "Widget_Box_white.webp"
    revision_sidecar = json.loads((tmp_path / f"{revision['id']}.json").read_text())
    assert revision_sidecar == {
        key: value for key, value in revision.items() if key != "balance"
    }
    assert (tmp_path / ".raw" / f"{revision['id']}.png").read_bytes() == revision_raw
    exported = client.get(revision["url"], headers=api_env)
    with Image.open(io.BytesIO(exported.content)) as image:
        assert image.format == "WEBP"
        assert image.size == (800, 800)
        edge_pixel = image.convert("RGB").getpixel((0, 400))
        assert isinstance(edge_pixel, tuple)
        assert edge_pixel[1] > 80
    assert client.get(root["url"], headers=api_env).content == parent_export


@pytest.mark.parametrize(
    ("overrides", "expected_status"),
    [
        ({"parent_id": None}, 404),
        ({"parent_id": "ffffffffffff"}, 404),
        ({"parent_id": "../outside"}, 404),
        ({"edit_instruction": None}, 422),
        ({"edit_instruction": "  \n\t"}, 422),
        ({"edit_instruction": "a" * 2001}, 422),
        ({"model": "unsupported"}, 422),
        ({"quality": "ultra"}, 422),
    ],
)
def test_refinement_rejects_invalid_requests_before_dispatch(
    overrides: dict[str, str | None],
    expected_status: int,
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    client = make_client()
    root = _generate(client, api_env, export_size="native")
    body = {"parent_id": root["id"], "edit_instruction": "Fix the shadow.", **overrides}

    response = client.post(
        "/api/refine",
        headers=api_env,
        json={key: value for key, value in body.items() if value is not None},
    )

    assert response.status_code == expected_status
    assert response.json()["detail"]
    assert fake_upstream_transport.call_count == 1


@pytest.mark.parametrize(
    ("output_size", "format_settings", "source_state", "export_size"),
    [
        ("800x800", "jpg", "missing", "800x800"),
        ("1000x1000", "webp", "deleted", "1000x1000"),
        ("160x100", "png", "retained", "native"),
    ],
)
def test_refinement_falls_back_to_legacy_product_image_and_fidelity_rules(
    output_size: str,
    format_settings: str,
    source_state: str,
    export_size: str,
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    client = make_client()
    root = _generate(
        client, api_env, export_size=export_size, export_format=format_settings
    )
    sidecar = tmp_path / f"{root['id']}.json"
    legacy = json.loads(sidecar.read_text(encoding="utf-8"))
    for key in (
        "root_id",
        "parent_id",
        "export_size",
        "export_format",
        "orig_name",
        "source_url",
        "prompt",
    ):
        del legacy[key]
    if source_state == "missing":
        del legacy["id"]
        del legacy["source_id"]
    elif source_state == "deleted":
        (tmp_path / ".sources" / f"{root['source_id']}.jpg").unlink()
    sidecar.write_text(json.dumps(legacy), encoding="utf-8")
    (tmp_path / ".raw" / f"{root['id']}.png").unlink()

    history_record = client.get("/api/history", headers=api_env).json()["items"][0]
    assert history_record["id"] == history_record["root_id"] == root["id"]
    revision = _refine(
        client, api_env, history_record["id"], "Remove the small smudge."
    )

    submitted = fake_upstream_transport.requests[-1]
    assert (
        submitted.images[0].image_bytes
        == client.get(root["url"], headers=api_env).content
    )
    assert submitted.images[0].filename == root["filename"]
    assert submitted.images[0].mime_type == root["mime"]
    assert "#FFFFFF" not in submitted.prompt
    assert root["prompt"] not in submitted.prompt
    if source_state == "retained":
        source = client.get(root["source_url"], headers=api_env).content
        assert [image.image_bytes for image in submitted.images[1:]] == [source]
        assert "Image 2" in submitted.prompt
        assert revision["source_url"] == root["source_url"]
    else:
        assert len(submitted.images) == 1
        assert "Image 2" not in submitted.prompt
        assert submitted.prompt.startswith(
            "Edit the supplied Product Image locally. Preserve its unaffected "
            "regions, lighting, framing, and already-corrected areas."
        )
        assert "source_url" not in revision
    assert (
        "Guardrails (yield to the current Edit Instruction on conflict): "
        "preserve packaging and badges, never outpaint cropped edges, "
        "and do not invent or rewrite authentic text."
    ) in submitted.prompt
    assert revision["source_id"] == legacy.get("source_id")
    assert revision["root_id"] == revision["parent_id"] == root["id"]
    assert revision["export_size"] == export_size
    assert revision["output_size"] == output_size
    assert revision["export_format"] == format_settings
    assert revision["export_filename"] == root["export_filename"]


@pytest.mark.parametrize("unreadable_image", ["raw", "source", "export"])
def test_refinement_warns_when_a_raw_or_exported_revision_or_retained_source_image_is_unreadable(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unreadable_image: str,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    client = make_client()
    root = _generate(client, api_env, export_size="native", export_format="jpg")
    raw_path = tmp_path / ".raw" / f"{root['id']}.png"
    exported_path = tmp_path / root["filename"]
    if unreadable_image == "raw":
        failed_path = raw_path
    elif unreadable_image == "source":
        failed_path = tmp_path / ".sources" / f"{root['source_id']}.jpg"
    else:
        raw_path.unlink()
        failed_path = exported_path
    read_bytes = Path.read_bytes

    def unreadable(path: Path) -> bytes:
        if path == failed_path:
            raise PermissionError("unreadable file")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    response = client.post(
        "/api/refine",
        headers=api_env,
        json={"parent_id": root["id"], "edit_instruction": "Remove the smudge."},
    )

    assert f"Unable to read Refinement image {failed_path}" in caplog.text
    if unreadable_image == "export":
        assert response.status_code == 404
        assert fake_upstream_transport.call_count == 1
    else:
        assert response.status_code == 200
        submitted = fake_upstream_transport.requests[-1]
        if unreadable_image == "raw":
            assert submitted.images[0].image_bytes == exported_path.read_bytes()
            assert len(submitted.images) == 2
        else:
            assert [image.image_bytes for image in submitted.images] == [
                raw_path.read_bytes()
            ]


def test_refinement_branches_and_submits_only_the_current_edit_instruction(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    root_raw = _cropped_product_png()
    fake_upstream_transport.set_image_response(root_raw)
    client = make_client()
    root = _generate(client, api_env, export_size="native", export_format="jpg")
    second_raw = _cropped_product_png("green")
    fake_upstream_transport.set_image_response(second_raw)
    second = _refine(
        client,
        api_env,
        root["id"],
        "Brighten the artwork.",
        quality="high",
        model="gpt-image-2.6-flare",
    )
    assert second["model"] == "gpt-image-2.6-flare"
    assert second["quality"] == "high"
    second_files = {
        path: path.read_bytes()
        for path in (
            tmp_path / second["filename"],
            tmp_path / f"{second['id']}.json",
            tmp_path / ".raw" / f"{second['id']}.png",
        )
    }
    fake_upstream_transport.set_image_response(_cropped_product_png("red"))

    continued = _refine(client, api_env, second["id"], "Clean the bottom corner.")
    sent = fake_upstream_transport.requests[-1]
    assert sent.images[0].image_bytes == second_raw
    assert "Brighten the artwork." not in sent.prompt
    assert "Clean the bottom corner." in sent.prompt
    assert root["prompt"] not in sent.prompt
    assert (sent.model, sent.quality) == ("gpt-image-2.6-flare", "high")
    assert continued["parent_id"] == second["id"]
    assert continued["root_id"] == root["id"]

    branch = _refine(client, api_env, root["id"], "Soften the contact shadow.")

    assert fake_upstream_transport.requests[-1].images[0].image_bytes == root_raw
    assert branch["parent_id"] == branch["root_id"] == root["id"]
    assert len({root["id"], second["id"], continued["id"], branch["id"]}) == 4
    assert {path: path.read_bytes() for path in second_files} == second_files
    assert branch["export_filename"] == "Widget_Box_white.jpg"
    exported = client.get(branch["url"], headers=api_env)
    assert exported.headers["content-disposition"] == (
        'attachment; filename="Widget_Box_white.jpg"'
    )
    archive = client.post(
        "/api/download-zip", headers=api_env, json={"filenames": [branch["filename"]]}
    )
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as zipped:
        assert zipped.namelist() == ["Widget_Box_white.jpg"]
        assert zipped.read("Widget_Box_white.jpg") == exported.content


def test_history_limits_complete_lineages_by_latest_revision_activity(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    client = make_client()
    root = _generate(client, api_env, export_size="native")
    legacy = _generate(client, api_env, export_size="native")
    first_edit = _refine(client, api_env, root["id"], "Restore badge.")
    second_edit = _refine(client, api_env, root["id"], "Soften shadow.")
    same_time_edits = sorted((first_edit, second_edit), key=lambda entry: entry["id"])
    for revision, created_at in (
        (root, 10),
        (legacy, 20),
        (first_edit, 30),
        (second_edit, 30),
    ):
        path = tmp_path / f"{revision['id']}.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["created_at"] = created_at
        if revision is legacy:
            for key in ("root_id", "parent_id", "export_size", "export_format"):
                del metadata[key]
        path.write_text(json.dumps(metadata), encoding="utf-8")
    (tmp_path / ".sources" / f"{root['source_id']}.jpg").unlink()

    response = client.get("/api/history?limit=1", headers=api_env)

    assert response.status_code == 200
    (group,) = response.json()["items"]
    assert group["root_id"] == root["id"]
    assert group["revision_count"] == 3
    assert group["id"] == same_time_edits[-1]["id"]
    assert group["export_filename"] == "Widget_Box_white.png"
    assert group["prompt"] == same_time_edits[-1]["prompt"]
    revisions = group["revisions"]
    assert [entry["id"] for entry in revisions] == [
        root["id"],
        *(entry["id"] for entry in same_time_edits),
    ]
    assert [entry["version"] for entry in revisions] == [1, 2, 3]
    assert [entry["parent_id"] for entry in revisions] == [None, root["id"], root["id"]]
    assert all("source_url" not in entry for entry in revisions)
    assert all(
        entry["export_filename"] == group["export_filename"] for entry in revisions
    )

    for url in ("/api/history", "/api/history?limit=200"):
        newest, older = client.get(url, headers=api_env).json()["items"]
        assert newest == group
        assert older["root_id"] == older["id"] == legacy["id"]
        assert older["revision_count"] == 1
        assert older["revisions"][0]["version"] == 1
        assert older["revisions"][0]["parent_id"] is None
        assert older["revisions"][0]["export_size"] == "native"
        assert older["revisions"][0]["export_format"] == "png"
    for limit in (0, 201):
        assert (
            client.get(f"/api/history?limit={limit}", headers=api_env).status_code
            == 422
        )


def test_refinement_records_exact_usage_as_an_independent_charge(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    fake_upstream_transport.set_image_response(_cropped_product_png())
    client = make_client()
    root = _generate(client, api_env, export_size="native")
    usage = {
        "input_tokens": 2000,
        "input_tokens_details": {"text_tokens": 400, "image_tokens": 1600},
        "output_tokens": 500,
        "total_tokens": 2500,
    }
    fake_upstream_transport.set_image_response(
        _cropped_product_png("green"), usage=usage
    )

    revision = _refine(client, api_env, root["id"], "Clean the bottom corner.")

    assert revision["usage"] == usage
    assert revision["cost_source"] == "usage"
    assert revision["cost_usd"] == pytest.approx(0.0298)
    assert revision["balance"]["used_usd"] == pytest.approx(
        root["balance"]["used_usd"] + 0.0298
    )
    balance = client.get("/api/balance", headers=api_env).json()
    assert balance["used_usd"] == revision["balance"]["used_usd"]


@pytest.mark.parametrize(
    ("failure", "status", "code", "retry_after"),
    [
        (None, 402, "BALANCE_BELOW_THRESHOLD", None),
        (
            UpstreamImageEditResponse(
                status_code=429,
                headers={"Retry-After": "7"},
                payload={
                    "error": {"code": "rate_limit_exceeded", "message": "Slow down"}
                },
            ),
            429,
            "UPSTREAM_RATE_LIMITED",
            "7",
        ),
        (
            UpstreamImageEditResponse(
                status_code=429,
                payload={
                    "error": {"code": "insufficient_quota", "message": "No quota"}
                },
            ),
            429,
            "INSUFFICIENT_QUOTA",
            None,
        ),
        (UpstreamTimeoutError("timed out"), 504, None, None),
        (
            UpstreamImageEditResponse(status_code=503, text="gateway unavailable"),
            503,
            None,
            None,
        ),
        (UpstreamImageEditResponse(payload={"data": []}), 502, None, None),
    ],
)
def test_refinement_failures_preserve_existing_revisions_and_balance(
    failure: UpstreamOutcome | None,
    status: int,
    code: str | None,
    retry_after: str | None,
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    config = (
        BalanceConfig(
            monthly_budget_usd=1.06,
            warn_threshold_usd=1.06,
            disable_threshold_usd=1.0,
        )
        if failure is None
        else None
    )
    client = make_client(
        config,
        upstream_gate=UpstreamGate(UpstreamGateConfig(ipm_limit=0, max_retries=0)),
    )
    fake_upstream_transport.set_image_response(_cropped_product_png())
    root = _generate(client, api_env, export_size="native")
    latest = _refine(client, api_env, root["id"], "Soften the contact shadow.")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    if failure is not None:
        fake_upstream_transport.enqueue(failure)

    response = client.post(
        "/api/refine",
        headers=api_env,
        json={
            "parent_id": latest["id"],
            "edit_instruction": "Clean the bottom corner.",
        },
    )

    assert response.status_code == status
    assert response.json()["detail"]
    assert response.json().get("code") == code
    assert response.headers.get("Retry-After") == retry_after
    if status == 402:
        assert response.json()["balance"] == latest["balance"]
    assert fake_upstream_transport.call_count == (2 if failure is None else 3)
    assert {
        path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
    } == before


@pytest.mark.anyio
@pytest.mark.parametrize("first_status", [200, 504])
async def test_only_one_refinement_per_lineage_can_dispatch_at_a_time(
    first_status: int,
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(
        upstream_gate=UpstreamGate(
            UpstreamGateConfig(max_concurrency=3, ipm_limit=0, max_retries=0)
        ),
    )
    upstream_response = fake_upstream_transport.set_image_response(
        _cropped_product_png()
    )
    root = _generate(client, api_env, export_size="native")
    child = _refine(client, api_env, root["id"], "Soften the shadow.")
    other_root = _generate(client, api_env, export_size="native")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_release(
        request: UpstreamImageEditRequest,
    ) -> UpstreamImageEditResponse:
        entered.set()
        await release.wait()
        if first_status == 504:
            raise UpstreamTimeoutError("timed out")
        return upstream_response

    fake_upstream_transport.enqueue(wait_for_release)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app),
        base_url="http://testserver",
        headers=api_env,
    ) as async_client:

        async def refine(parent_id: str) -> httpx.Response:
            return await async_client.post(
                "/api/refine",
                json={"parent_id": parent_id, "edit_instruction": "Clean the corner."},
            )

        first = asyncio.create_task(refine(root["id"]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            conflict = await asyncio.wait_for(refine(child["id"]), timeout=5)
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["detail"]
            assert fake_upstream_transport.call_count == 4
            other = await asyncio.wait_for(refine(other_root["id"]), timeout=5)
            assert other.status_code == 200, other.text
        finally:
            release.set()
            first_response = await first

        assert first_response.status_code == first_status, first_response.text
        retry = await refine(child["id"])
        assert retry.status_code == 200, retry.text
        assert retry.json()["parent_id"] == child["id"]
        assert fake_upstream_transport.call_count == 6


def test_refinement_shares_the_generation_rate_limit(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(
        upstream_gate=UpstreamGate(
            UpstreamGateConfig(ipm_limit=1, queue_timeout_seconds=1, max_retries=0),
            clock=lambda: 10.0,
        )
    )
    fake_upstream_transport.set_image_response(_cropped_product_png())
    root = _generate(client, api_env, export_size="native")

    response = client.post(
        "/api/refine",
        headers=api_env,
        json={"parent_id": root["id"], "edit_instruction": "Clean the bottom corner."},
    )

    assert response.status_code == 429
    assert response.json()["code"] == "UPSTREAM_QUEUE_TIMEOUT"
    assert response.headers["Retry-After"] == "60"
    assert fake_upstream_transport.call_count == 1
    assert (
        client.get("/api/history", headers=api_env).json()["items"][0]["id"]
        == root["id"]
    )


def test_generation_accepts_line_wrapped_upstream_base64(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    wrapped_base64 = base64.encodebytes(_cropped_product_png()).decode("ascii")
    fake_upstream_transport.set_response({"data": [{"b64_json": wrapped_base64}]})
    client = make_client()
    product_image = _generate(client, api_env, export_size="native")
    assert client.get(product_image["url"], headers=api_env).status_code == 200


@pytest.mark.parametrize("refine", [False, True], ids=["generate", "refine"])
@pytest.mark.parametrize("stage", ["decode", "post-process", "persist"])
def test_post_charge_failure_preserves_balance_and_existing_revisions(
    make_client: ClientFactory,
    api_env: dict[str, str],
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    refine: bool,
    stage: str,
) -> None:
    png = _cropped_product_png()
    fake_upstream_transport.set_image_response(png)
    client = make_client()
    root = _generate(client, api_env, export_size="native") if refine else None
    if stage == "decode":
        fake_upstream_transport.set_response({"data": [{"b64_json": "aGk"}]})
    elif stage == "post-process":
        fake_upstream_transport.set_image_response(b"not an image")
    else:
        raw_dir = tmp_path / ".raw"
        if root:
            raw_dir.rename(tmp_path / ".raw-backup")
        raw_dir.write_text("not a directory", encoding="utf-8")
    before = {path.name for path in tmp_path.iterdir() if not path.name.startswith(".")}

    if root:
        response = client.post(
            "/api/refine",
            headers=api_env,
            json={"parent_id": root["id"], "edit_instruction": "Soften the shadow."},
        )
    else:
        response = client.post(
            "/api/generate",
            headers=api_env,
            files={"file": ("Widget Box.png", png, "image/png")},
            data={"prompt": "Preserve the studio lighting.", "export_size": "native"},
        )

    assert response.status_code == 502
    body = response.json()
    assert body["detail"]
    assert body["balance"] == client.get("/api/balance", headers=api_env).json()
    assert body["balance"]["used_usd"] == pytest.approx(0.08 if root else 0.04)
    items = client.get("/api/history", headers=api_env).json()["items"]
    assert [(item["id"], item["revision_count"]) for item in items] == (
        [(root["id"], 1)] if root else []
    )
    assert {
        path.name for path in tmp_path.iterdir() if not path.name.startswith(".")
    } == before
    assert any(
        record.name == "product_studio.generation"
        and stage in record.getMessage()
        and record.exc_info
        and record.exc_info[2] is not None
        for record in caplog.records
    )
