Status: accepted

# Single Built-In Scene Preset With Cutout Cleanup and Conditional Framing

We consolidate built-in **Scene Presets** into one default white-background preset (`aliexpress_white`) designed for `/images/edits` models rather than maintaining multiple overlapping presets or pasting long multi-section retouching SOPs. Its prompt explicitly isolates the physical product onto `#FFFFFF`—calling out both exterior surfaces and interior holes, cutouts, handles, gaps, and transparent areas—while splitting framing into two branches: complete products center at 75–80% with a subtle natural contact shadow, whereas partially visible or edge-cropped close-ups keep their exact crop and proportions without outpainting, extra shadow, or recentering (padding outside original boundaries with `#FFFFFF` when square framing is required).

## Considered Options

- **“Replace only the background” with heavy negative preservation rules (commit `6bbb4e4`)**: prevented outpainting on cropped photos, but induced pixel-copy bias in image-edit models—causing original tabletop backgrounds visible through interior holes/cutouts to remain yellow, clashing with UI/watermark removal via unconditional "never reconstruct", and keeping ambient color casts by saying "keep lighting" instead of actively correcting studio lighting.
- **Verbatim long-form retouching SOP (~7,500 chars)**: articulated complete vs. partial framing well, but included non-executable instructions for `/images/edits` (such as manual masking/undo steps and pixel output dimensions), omitted external screenshot UI/watermark removal while protecting all "interface elements", and reinforced background-cleanup hesitation with repeated "when uncertain, leave unchanged" clauses.
- **Multiple built-in Scene Presets for complete vs. cropped products**: avoids conditional branching in one prompt, but forces operators to manually switch presets inside mixed **Batches** containing both hero shots and cropped detail photos.

## Consequences

- **Clean cutouts without hallucinated geometry**: separating "external UI/watermark occlusion (allowed local surface restoration)" from "edge-cropped or missing product parts (strictly forbidden outpainting)" lets the model clean overlays and interior holes without inventing cropped geometry or rewriting blurry/partial text.
- **Compact and editable in the UI**: keeping the default prompt concise (~260 words instead of a multi-page SOP) preserves high instruction weight for `/images/edits` and keeps the collapsible prompt editor practical for quick per-batch tweaks.
