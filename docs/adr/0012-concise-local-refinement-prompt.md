Status: accepted

# Concise Local Refinement Prompt Without Root Prompt Appending

We assemble **Refinement** prompts from three compact sections—image roles (preserving unaffected regions, lighting, framing, and already-corrected areas of the current **Revision**, while consulting the retained **Source Image** only to recover lost or degraded details), the user's current **Edit Instruction** as highest priority, and three conflict-yielding fidelity guardrails (preserve packaging and badges, never outpaint cropped edges, and do not invent or rewrite authentic text)—without appending the root (`v1`) generation prompt or hardcoding a `#FFFFFF` background clause. Because the edit starts directly from the current **Revision** (`Image 1`), omitting the full ~260-word **Scene Preset** keeps instruction weight focused on the targeted **Edit Instruction**, avoids full re-generation or conflicting background constraints on custom presets, and keeps the prompt audit viewer clear by separating the **Edit Instruction** from a collapsed-by-default full upstream prompt view. This refines ADR-0011 by replacing its root-prompt baseline suffix while keeping ADR-0011's dual-image `/v1/images/edits` flow, `.raw/` cache, and non-destructive **Revision** lineage intact.

## Considered Options

- **Keep appending the root (`v1`) prompt as a low-priority baseline (ADR-0011)**: was intended to retain custom **Scene Preset** style and ADR-0008 fidelity rules, but appending ~260 words of initial cutout/recentering/relighting imperatives diluted short **Edit Instructions**, encouraged broad redraws, and made the prompt audit viewer look as if the user's **Edit Instruction** had mixed in the previous prompt.
- **Retain an explicit background preservation clause (e.g., "keep `#FFFFFF` unless asked")**: redundant once `Image 1` already instructs the model to preserve unaffected regions and backend post-processing (`image_codec.py`) normalizes outer near-white pixels on pure-white exports, while adding unnecessary tokens and potential conflict with custom non-white **Scene Presets**.
- **Hide the assembled upstream prompt completely in the compare modal**: removes visual confusion, but sacrifices ADR-0010's self-contained prompt audit trail needed when troubleshooting upstream model behavior.

## Consequences

- **Higher signal-to-noise for local edits**: upstream `/v1/images/edits` calls receive ~70 words of framing around the **Edit Instruction** instead of replaying initial generation instructions, and backend **Refinement** no longer needs to load the root (`v1`) sidecar just to read its prompt.
- **Cleaner prompt audit UX**: for **Refinement** **Revisions**, expanding the prompt viewer displays the **Edit Instruction** with its own copy button first, while tucking the exact assembled upstream prompt and copy button behind a secondary collapsed-by-default disclosure; `v1` records and legacy sidecars continue working without data migration.
