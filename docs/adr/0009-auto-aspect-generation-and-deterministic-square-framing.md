Status: accepted

# Auto-Aspect Upstream Generation and Deterministic Square Framing

We pass `size="auto"` to upstream `/images/edits` requests instead of hardcoding `1024x1024`, and move `1:1` e-commerce canvas framing (`1000x1000` / `800x800`) out of the **Scene Preset** prompt into deterministic backend post-processing while continuing to persist a single WYSIWYG **Product Image** per generation. Passing a non-square edge-cropped **Source Image** into a fixed `1024x1024` generation canvas creates large empty side margins that image-edit models naturally fill by outpainting cropped geometry, buttons, or casing; generating at the **Source Image**'s native aspect ratio eliminates outpainting structurally and leaves the model focused solely on white-background isolation, interior cutout cleanup, overlay removal, and lighting correction. This refines ADR-0008 by removing model-side square padding from the default **Scene Preset** prompt while keeping ADR-0008's single-preset structure and dual complete-vs-cropped fidelity rules.

## Considered Options

- **Separate segmentation/matting pipeline alongside GPT Image**: prevents generative outpainting altogether, but breaks unified lighting normalization, interior-cutout cleanup, and UI/watermark surface restoration while adding a second model/service stack.
- **Fixed 3-bucket upstream size mapping (`1024x1536`, `1536x1024`, `1024x1024`)**: removes most aspect mismatch, but still leaves residual padding slack on non-2:3 / non-3:2 ratios where models can outpaint cropped edges, whereas `size="auto"` matches arbitrary source ratios closely (verified `<0.02%` delta on `1401x2009`).
- **Keep `ImageOps.fit` center-cropping during post-processing**: guarantees a full square output without padding, but silently crops non-square generated images and discards visible product content.
- **Persist both the raw auto-aspect model output and the square export**: enables re-exporting without regenerating, but complicates the single-file **Product Image** model across **Batch** cards, compare preview, **History**, and **Batch Export**.
- **Simple centered pad only for complete products**: avoids subject-box computation, but leaves distant complete products undersized on `1:1` e-commerce canvases compared to deterministic ~80% subject centering.

## Consequences

- **Deterministic square post-processing without seams or secondary cropping**: after flattening alpha to `#FFFFFF`, backend post-processing applies an edge-connected near-white flood-fill (`#FFFFFF` normalization on outer off-white pixels such as RGB `253–254`) to prevent faint seams against pure-white padding. For `1000x1000` / `800x800` exports, images with any edge-contacting subject pixels are contained without recropping and aligned flush to the cropped edge (centered if opposite edges on the padded axis are both cropped); images with all four edges clear are auto-fitted by subject bounding box to ~80% centered on `#FFFFFF` while conservatively preserving subtle contact shadows.
- **Updated `native` export semantics and UI copy**: selecting `export_size="native"` encodes the upstream auto-aspect generated image directly as the persisted **Product Image** at its native aspect ratio and dimensions without square padding, and UI labels update from `1024×1024（模型原生）` to `原图比例（模型原生）` (and `原图比例` in summaries).
- **Single-file WYSIWYG contract preserved**: only the post-processed **Product Image** for the selected `export_size` is saved to `OUTPUT_DIR`, so **Batch** previews, **History**, and exports always match identically; switching between `native` and square requires regenerating with the new `export_size`.
