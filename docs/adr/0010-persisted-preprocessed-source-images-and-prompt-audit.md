Status: accepted

# Persisted Preprocessed Source Images and Prompt Audit Metadata

When a **Product Image** generation succeeds, we persist the preprocessed sRGB JPEG **Source Image**—the exact normalized image sent to the upstream model (EXIF-oriented, sRGB-converted, flattened to white, capped at `2048px`, JPEG quality 95)—into `OUTPUT_DIR/.sources/` deduplicated by content hash, and record its reference (`source_id`, `source_url`) along with the exact submitted `prompt` in the **Product Image** sidecar JSON. **History** exposes the retained **Source Image** for side-by-side compare sliders and provides a collapsed-by-default prompt viewer for troubleshooting, while uploads and `POST /api/preview` remain stateless (per ADR-0007) and retention follows the existing manual lifecycle of `OUTPUT_DIR` without automatic TTL eviction.

## Considered Options

- **Persist the raw uploaded bytes (including original HEIC or multi-megabyte photos)**: helps debug rare preprocessing defects, but inflates disk usage and cannot be rendered directly in non-Safari browsers for **History** comparison; persisting the preprocessed sRGB JPEG alongside the existing `preprocess` report faithfully preserves what the model actually saw while remaining compact and universally renderable.
- **Store Source Images flat in `OUTPUT_DIR` or without content-hash deduplication**: risks mixing inputs with exported **Product Images** and duplicates storage whenever the same **Source Image** is retried, regenerated, or later refined across multiple edits.
- **Persist Source Images on upload or before upstream completion**: keeps inputs even when upstream generation fails, but breaks ADR-0007's stateless preview model and accumulates orphaned files in `.sources/` with no **Product Image** sidecar referencing them.
- **Keep retained Source Images backend-only for manual disk inspection**: avoids **History** UI changes, but still forces operators to SSH into the host to inspect user feedback instead of comparing images and checking the submitted prompt directly in **History**.

## Consequences

- **Self-contained troubleshooting in History**: operators and users can reproduce feedback directly in the **History** modal with an interactive **Source Image** / **Product Image** compare slider and a collapsed-by-default view of the exact prompt used.
- **Clean export isolation and backward compatibility**: keeping deduplicated inputs under `OUTPUT_DIR/.sources/` prevents them from leaking into **Batch Export** (**ZIP Export** or **Folder Export**), and pre-existing **History** records without `source_id` or `prompt` degrade gracefully to single-image preview without the prompt disclosure.
- **Foundation for future multi-turn editing**: every newly generated **Product Image** carries a stable, deduplicated **Source Image** reference on disk, allowing future iterative editing workflows to reuse the retained **Source Image** from both **Batch** and **History** without re-uploading.
- **Manual retention**: retained **Source Images** grow alongside **Product Images** inside the existing `OUTPUT_DIR` volume and are cleaned up manually when needed rather than evicted automatically.
