# Product Studio

A local-first studio for turning raw product photos and mobile screenshots into clean, pure-white e-commerce main images in batches.

## Language

**Source Image**:
An uploaded product photo or screenshot submitted for white-background generation and retained alongside its generated **Product Images** for side-by-side comparison and troubleshooting.
_Avoid_: Input file, raw upload, original photo

**Product Subject**:
The complete physical item for sale in a **Source Image**—whether a standalone device/accessory or a boxed retail package—including its outer packaging, printed cover graphics, logos, and product condition or specification badges. Printed product artwork on packaging is part of the packaging surface, not a separate **Product Subject**.
_Avoid_: Main product, cover item, inner product

**Product Image**:
A generated white-background output image produced from a **Source Image** and persisted on disk.
_Avoid_: Result, output file, artifact

**Batch**:
The current in-browser working set of **Source Images** and their generated **Product Images** in the batch workspace.
_Avoid_: Queue, list, job

**History**:
Previously generated **Product Images** persisted on disk across sessions, browsed outside the current **Batch** alongside their retained **Source Images** and generation context when available.
_Avoid_: Archive, logs

**Batch Export**:
Downloading multiple completed **Product Images** together in one action, as opposed to downloading a single image from its card or preview modal.
_Avoid_: Bulk save, mass download

**ZIP Export**:
A **Batch Export** mode that packages completed **Product Images** into a single ZIP archive.
_Avoid_: Archive download, bundle

**Folder Export**:
A **Batch Export** mode that writes completed **Product Images** directly as individual files into a user-chosen local folder without archiving.
_Avoid_: Multi-download, direct download, bulk save

**Export Filename**:
The human-readable filename presented to the user when saving a **Product Image**, derived from its **Source Image** name without internal random identifiers.
_Avoid_: Display name, clean filename

**Global Defaults**:
The server-persisted generation and export settings (model, quality, concurrency, export size, and export format) shared across all browsers, updated only when explicitly saved.
_Avoid_: Browser settings, local config, cached preferences

**Scene Preset**:
A built-in or user-saved prompt configuration selected for a **Batch** to define how **Source Images** are transformed into **Product Images**.
_Avoid_: Template, style preset, prompt template

**Refinement**:
An iterative edit that takes an existing **Product Image**, its retained **Source Image** (when available), and an **Edit Instruction** to produce a new **Revision** of that **Product Image**.
_Avoid_: Re-edit, follow-up edit, tweak

**Edit Instruction**:
A per-image change request entered by the user for a single **Refinement**, distinct from the batch-wide **Scene Preset**.
_Avoid_: Follow-up prompt, tweak note, edit prompt

**Revision**:
One versioned **Product Image** within a **Refinement** lineage (such as `v1`, `v2`, `v3`), where the currently selected **Revision** is used for card previews and **Batch Export**.
_Avoid_: Variant, snapshot, iteration
