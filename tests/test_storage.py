from __future__ import annotations

import json
import logging
import zipfile
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import assert_type

import pytest

from product_studio.balance import BalanceConfig, BalanceLedger, compute_key_fingerprint
from product_studio.storage import (
    ProductImageStore,
    ProductImageWrite,
    ResolvedProductImage,
    allocate_unique_export_filename,
    atomic_write_bytes,
    atomic_write_json,
    derive_export_filename,
)


def test_atomic_write_bytes_creates_parents_replaces_existing_and_leaves_no_tmp(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nested" / "product.png"
    atomic_write_bytes(target, b"first-version")
    assert target.read_bytes() == b"first-version"

    atomic_write_bytes(target, b"second-version")
    assert target.read_bytes() == b"second-version"
    assert [p.name for p in target.parent.iterdir()] == ["product.png"]


def test_atomic_write_json_preserves_utf8_and_existing_file_on_failure(
    tmp_path: Path,
) -> None:
    target = tmp_path / "meta.json"
    atomic_write_json(target, {"name": "白底主图", "count": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "name": "白底主图",
        "count": 1,
    }
    assert "白底主图" in target.read_text(encoding="utf-8")

    with pytest.raises(TypeError):
        atomic_write_json(target, {"bad": object()})

    assert json.loads(target.read_text(encoding="utf-8")) == {
        "name": "白底主图",
        "count": 1,
    }
    assert [p.name for p in tmp_path.iterdir()] == ["meta.json"]


def test_derive_export_filename_strips_internal_prefix_and_handles_edge_cases() -> None:
    assert (
        derive_export_filename("a1b2c3d4e5f6_SKU_1001_white.png")
        == "SKU_1001_white.png"
    )
    assert (
        derive_export_filename("ABCDEF012345_粘贴图片_white.png")
        == "粘贴图片_white.png"
    )
    assert derive_export_filename("sample.png") == "sample.png"
    assert derive_export_filename("dir/a1b2c3d4e5f6_mug_white.jpg") == "mug_white.jpg"
    assert derive_export_filename("") == "product_white.png"
    assert derive_export_filename("..") == "product_white.png"


def test_allocate_unique_export_filename_deduplicates_case_insensitively() -> None:
    used: set[str] = set()
    allocated = [
        allocate_unique_export_filename("mug_white_2.png", used),
        allocate_unique_export_filename("mug_white.png", used),
        allocate_unique_export_filename("MUG_white.png", used),
        allocate_unique_export_filename("mug_white.png", used),
    ]
    assert allocated == [
        "mug_white_2.png",
        "mug_white.png",
        "MUG_white_3.png",
        "mug_white_4.png",
    ]


def test_product_image_store_saves_image_and_sidecar_atomically(
    tmp_path: Path,
) -> None:
    store = ProductImageStore(tmp_path / "outputs")
    image_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    source_image_bytes = b"\xff\xd8\xfffake-source-image"
    source_id = sha256(source_image_bytes).hexdigest()

    meta = store.save_product_image(
        ProductImageWrite(
            item_id="a1b2c3d4e5f6",
            image_bytes=image_bytes,
            raw_png=image_bytes,
            ext="png",
            mime_type="image/png",
            output_size="1000x1000",
            export_size="1000x1000",
            export_format="png",
            source_filename="SKU 42 / hero!.jpg",
            source_image_bytes=source_image_bytes,
            prompt="保持包装\n保留  文字",
            model="gpt-image-2.5-sunburst",
            quality="medium",
            elapsed=1.25,
            usage={"total_tokens": 120},
            cost_usd=0.021289,
            cost_source="usage",
            key_fingerprint="deadbeef1234",
            preprocess={"orig_size": "1200x1200"},
            created_at=1764158400,
        )
    )

    assert meta["id"] == "a1b2c3d4e5f6"
    filename = meta.get("filename")
    assert filename == "a1b2c3d4e5f6_hero_white.png"
    assert meta.get("export_filename") == "hero_white.png"
    assert meta.get("orig_name") == "SKU 42 / hero!.jpg"
    assert meta.get("url") == "/api/outputs/a1b2c3d4e5f6_hero_white.png"
    assert meta.get("mime") == "image/png"
    assert meta.get("output_size") == "1000x1000"
    assert meta.get("source_id") == source_id
    assert meta.get("source_url") == f"/api/sources/{source_id}.jpg"
    assert meta.get("prompt") == "保持包装\n保留  文字"
    assert meta.get("cost_usd") == pytest.approx(0.021289, abs=1e-6)
    assert meta.get("cost_source") == "usage"
    assert meta.get("key_fingerprint") == "deadbeef1234"
    assert meta.get("created_at") == 1764158400

    saved_img = store.output_dir / filename
    saved_json = store.output_dir / "a1b2c3d4e5f6.json"
    assert saved_img.read_bytes() == image_bytes
    assert (store.output_dir / ".sources" / f"{source_id}.jpg").read_bytes() == (
        source_image_bytes
    )
    assert json.loads(saved_json.read_text(encoding="utf-8")) == meta
    assert sorted(p.name for p in store.output_dir.iterdir()) == [
        ".raw",
        ".sources",
        "a1b2c3d4e5f6.json",
        "a1b2c3d4e5f6_hero_white.png",
    ]

    resolved = store.resolve_product_image(filename)
    assert isinstance(resolved, ResolvedProductImage)
    assert resolved.path == saved_img.resolve()
    assert resolved.export_filename == "hero_white.png"


def test_resolve_product_image_blocks_path_traversal_hidden_files_and_symlinks(
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    (outputs / "a1b2c3d4e5f6_lamp_white.png").write_bytes(b"ok")
    (outputs / ".hidden.png").write_bytes(b"hidden")
    (outputs / ".settings").mkdir()
    (outputs / ".settings" / "global_defaults.json").write_text("{}", encoding="utf-8")
    (outputs / "nested").mkdir()
    (outputs / "nested" / "sub.png").write_bytes(b"nested")

    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")
    (outputs / "escape_link.png").symlink_to(outside)
    (outputs / "settings_link.json").symlink_to(
        outputs / ".settings" / "global_defaults.json"
    )

    store = ProductImageStore(outputs)

    valid = store.resolve_product_image("a1b2c3d4e5f6_lamp_white.png")
    assert valid is not None
    assert valid.export_filename == "lamp_white.png"

    blocked_names = [
        "",
        ".",
        "..",
        "../secret.png",
        "..\\secret.png",
        str(outside),
        "nested/sub.png",
        "nested",
        ".hidden.png",
        ".settings",
        ".settings/global_defaults.json",
        "escape_link.png",
        "settings_link.json",
        "missing.png",
        "bad\x00name.png",
    ]
    for candidate in blocked_names:
        assert store.resolve_product_image(candidate) is None, candidate


def test_list_history_sorts_newest_first_backfills_legacy_fields_and_skips_orphans(
    tmp_path: Path,
) -> None:
    empty_store = ProductImageStore(tmp_path / "does_not_exist")
    assert empty_store.list_history() == []

    outputs = tmp_path / "outputs"
    outputs.mkdir()

    older_img = "aaaaaaaaaaaa_lamp_white.png"
    newer_img = "bbbbbbbbbbbb_mug_white.png"
    (outputs / older_img).write_bytes(b"lamp")
    (outputs / newer_img).write_bytes(b"mug")

    (outputs / "aaaaaaaaaaaa.json").write_text(
        json.dumps(
            {
                "id": "aaaaaaaaaaaa",
                "filename": older_img,
                "model": "gpt-image-2.5-sunburst",
                "usage": {
                    "input_tokens": 1067,
                    "input_tokens_details": {"image_tokens": 928, "text_tokens": 139},
                    "output_tokens": 439,
                    "output_tokens_details": {"image_tokens": 439, "text_tokens": 0},
                },
                "created_at": 1700000100,
            }
        ),
        encoding="utf-8",
    )
    (outputs / "bbbbbbbbbbbb.json").write_text(
        json.dumps(
            {
                "id": "bbbbbbbbbbbb",
                "filename": newer_img,
                "export_filename": "custom_mug_white.png",
                "cost_usd": 0.03,
                "cost_source": "usage",
                "created_at": 1700000200,
            }
        ),
        encoding="utf-8",
    )
    (outputs / "cccccccccccc.json").write_text(
        json.dumps(
            {
                "id": "cccccccccccc",
                "filename": "cccccccccccc_missing_white.png",
                "created_at": 1700000300,
            }
        ),
        encoding="utf-8",
    )
    (outputs / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (outputs / "not_a_dict.json").write_text("[]", encoding="utf-8")

    store = ProductImageStore(outputs)
    items = store.list_history(limit=40)
    assert [item["id"] for item in items] == ["bbbbbbbbbbbb", "aaaaaaaaaaaa"]

    assert items[0].get("export_filename") == "custom_mug_white.png"
    assert items[0].get("cost_usd") == pytest.approx(0.03, abs=1e-6)
    assert items[0].get("cost_source") == "usage"

    assert items[1].get("export_filename") == "lamp_white.png"
    assert items[1].get("cost_usd") == pytest.approx(0.021289, abs=1e-6)
    assert items[1].get("cost_source") == "usage"

    limited = store.list_history(limit=1)
    assert [item["id"] for item in limited] == ["bbbbbbbbbbbb"]


@pytest.mark.parametrize(
    "contents", ["{broken", "[]", None], ids=["json", "shape", "io"]
)
def test_history_and_revision_lookup_warn_when_skipping_unreadable_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    contents: str | None,
) -> None:
    item_id = "aaaaaaaaaaaa"
    sidecar = tmp_path / f"{item_id}.json"
    sidecar.write_text(contents if contents is not None else "{}", encoding="utf-8")
    if contents is None:
        read_text = Path.read_text

        def unreadable(path: Path, *args: str, **kwargs: str) -> str:
            if path == sidecar:
                raise PermissionError("unreadable file")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
    store = ProductImageStore(tmp_path)

    assert store.list_history() == []
    assert f"Skipping Product Image sidecar {sidecar}" in caplog.text
    caplog.clear()
    assert store.get_revision_record(item_id) is None
    assert f"Skipping Product Image sidecar {sidecar}" in caplog.text


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, RuntimeError])
def test_raw_revision_resolution_warns_only_on_unexpected_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: type[Exception],
) -> None:
    revision_id = "aaaaaaaaaaaa"
    raw_path = tmp_path / ".raw" / f"{revision_id}.png"
    resolve = Path.resolve

    def resolve_path(path: Path, strict: bool = False) -> Path:
        if path == raw_path and error is not FileNotFoundError:
            raise error("Unable to resolve raw Revision")
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_path)

    assert ProductImageStore(tmp_path).resolve_raw_image(revision_id) is None
    warnings = caplog.record_tuples
    if error is FileNotFoundError:
        assert warnings == []
    else:
        assert warnings == [
            (
                "product_studio.storage",
                logging.WARNING,
                f"Unable to resolve contained file {raw_path} ({error.__name__})",
            )
        ]


@pytest.mark.parametrize("directory_name", [".raw", ".sources"])
def test_retained_image_resolution_warns_when_directory_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    directory_name: str,
) -> None:
    directory = tmp_path / directory_name
    is_symlink = Path.is_symlink

    def check_symlink(path: Path) -> bool:
        if path == directory:
            raise PermissionError("unreadable parent")
        return is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", check_symlink)
    store = ProductImageStore(tmp_path)
    if directory_name == ".raw":
        assert store.resolve_raw_image("a" * 12) is None
    else:
        assert store.resolve_source_image(f"{'a' * 64}.jpg") is None
    assert any(
        record.levelno == logging.WARNING
        and str(directory) in record.getMessage()
        and "PermissionError" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("stored_cost", [True, False, "invalid", None])
@pytest.mark.parametrize(
    ("usage", "expected_cost", "expected_source"),
    [({"output_tokens": 500}, 0.015, "usage"), ({}, 0.04, "fallback")],
)
def test_history_recomputes_invalid_revision_costs(
    tmp_path: Path,
    stored_cost: object,
    usage: dict[str, int],
    expected_cost: float,
    expected_source: str,
) -> None:
    item_id = "aaaaaaaaaaaa"
    filename = f"{item_id}_lamp_white.png"
    (tmp_path / filename).write_bytes(b"lamp")
    (tmp_path / f"{item_id}.json").write_text(
        json.dumps(
            {
                "id": item_id,
                "filename": filename,
                "model": "gpt-image-2.5-sunburst",
                "usage": usage,
                "cost_usd": stored_cost,
                "cost_source": "invalid",
            }
        ),
        encoding="utf-8",
    )

    (lineage,) = ProductImageStore(tmp_path).list_history()
    (revision,) = lineage["revisions"]
    assert (revision.get("cost_usd"), revision.get("cost_source")) == (
        expected_cost,
        expected_source,
    )
    assert (lineage.get("cost_usd"), lineage.get("cost_source")) == (
        expected_cost,
        expected_source,
    )


def test_build_zip_export_deduplicates_export_filenames_and_rejects_traversal(
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")

    files = {
        "aaaaaaaaaaaa_mug_white.png": b"first",
        "bbbbbbbbbbbb_MUG_white.png": b"second",
        "cccccccccccc_mug_white.png": b"third",
        "dddddddddddd_cup_white.jpg": b"fourth",
    }
    for name, content in files.items():
        (outputs / name).write_bytes(content)

    store = ProductImageStore(outputs)

    zip_buffer = store.build_zip_export(
        [
            "../secret.png",
            "missing.png",
            *files.keys(),
        ]
    )
    assert zip_buffer is not None
    with zipfile.ZipFile(zip_buffer, "r") as archive:
        assert archive.namelist() == [
            "mug_white.png",
            "MUG_white_2.png",
            "mug_white_3.png",
            "cup_white.jpg",
        ]
        assert archive.read("mug_white.png") == b"first"
        assert archive.read("MUG_white_2.png") == b"second"
        assert archive.read("mug_white_3.png") == b"third"
        assert archive.read("cup_white.jpg") == b"fourth"

    assert store.build_zip_export(["../secret.png", "missing.png"]) is None


def test_list_records_in_period_filters_time_window_fingerprint_and_deduplicates_ids(
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "outputs"
    outputs.mkdir()

    start_ts = 1_762_000_000.0
    end_ts = 1_764_592_000.0

    def _write_meta(name: str, payload: object) -> None:
        (outputs / name).write_text(json.dumps(payload), encoding="utf-8")

    _write_meta(
        "01_before.json",
        {"id": "before", "created_at": start_ts - 1, "key_fingerprint": "fp-alpha"},
    )
    _write_meta(
        "02_at_end.json",
        {"id": "at_end", "created_at": end_ts, "key_fingerprint": "fp-alpha"},
    )
    _write_meta(
        "03_match_fp.json",
        {"id": "match_fp", "created_at": start_ts, "key_fingerprint": "fp-alpha"},
    )
    _write_meta(
        "04_duplicate_id.json",
        {"id": "match_fp", "created_at": start_ts + 10, "key_fingerprint": "fp-alpha"},
    )
    _write_meta(
        "05_other_fp.json",
        {"id": "other_fp", "created_at": start_ts + 20, "key_fingerprint": "fp-beta"},
    )
    _write_meta(
        "06_legacy_no_fp.json",
        {
            "created_at": start_ts + 30,
            "model": "gpt-image-2.5-sunburst",
            "usage": {"output_tokens": 500},
        },
    )
    _write_meta("07_bad_ts.json", {"id": "bad_ts", "created_at": "not-a-number"})
    (outputs / "08_corrupt.json").write_text("{corrupt", encoding="utf-8")

    store = ProductImageStore(outputs)

    with_legacy = store.list_records_in_period(
        start_ts=start_ts,
        end_ts=end_ts,
        key_fingerprint="fp-alpha",
        include_unfingerprinted=True,
    )
    assert [rec["id"] for rec in with_legacy] == ["match_fp", "06_legacy_no_fp"]
    legacy_record = with_legacy[1]
    assert assert_type(legacy_record["id"], str) == "06_legacy_no_fp"
    assert assert_type(legacy_record["created_at"], float) == start_ts + 30
    assert assert_type(legacy_record.get("usage"), object | None) == {
        "output_tokens": 500
    }

    without_legacy = store.list_records_in_period(
        start_ts=start_ts,
        end_ts=end_ts,
        key_fingerprint="fp-alpha",
        include_unfingerprinted=False,
    )
    assert [rec["id"] for rec in without_legacy] == ["match_fp"]


def test_balance_ledger_reads_legacy_period_records_via_injected_image_store(
    tmp_path: Path,
) -> None:
    ledger_root = tmp_path / "ledger_root"
    custom_store_dir = tmp_path / "custom_store_outputs"
    custom_store_dir.mkdir()

    nov_ts = int(datetime(2026, 11, 20, 10, 0, tzinfo=UTC).timestamp())
    api_key = "sk-injected-store-key"
    (custom_store_dir / "legacy_item.json").write_text(
        json.dumps(
            {
                "id": "legacy_item",
                "model": "gpt-image-2.5-sunburst",
                "cost_usd": 0.075,
                "cost_source": "usage",
                "key_fingerprint": compute_key_fingerprint(api_key),
                "created_at": nov_ts,
            }
        ),
        encoding="utf-8",
    )

    custom_store = ProductImageStore(custom_store_dir)
    now = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    ledger = BalanceLedger(
        ledger_root,
        image_store=custom_store,
        config_loader=BalanceConfig,
        now_fn=lambda: now,
    )

    status = ledger.get_status(api_key)
    assert status["request_count"] == 1
    assert status["used_usd"] == pytest.approx(0.075, abs=1e-6)
