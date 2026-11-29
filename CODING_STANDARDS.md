# Coding Standards

Judgement-call standards for review and UI changes. Tooling (`./scripts/check.sh`) enforces Python lint/format/types, JS syntax, glossary copy checks, and headless Chrome layout invariants; this file covers what automated checks cannot.

## Frontend Overlays & Stacking

- Keep fixed overlays and mobile bottom sheets outside lower `z-index` sticky stacking contexts (such as `<header>`) or ensure their stacking level stays above fixed docks so underlying controls cannot paint over or intercept taps.
- Modal drawers and mobile sheets must trap keyboard focus (`Tab` / `Shift+Tab`), close on `Escape`, and restore focus to the trigger element on close.

## Desktop / Mobile State & Layout Scope

- Derive shared UI state in `src/product_studio/static/ui_logic.js` and sync paired desktop/mobile controls through shared helpers instead of duplicating DOM mutations.
- Scope mobile-only rearrangements inside responsive breakpoints so mobile changes do not unintentionally alter desktop layout unless desktop restructuring is explicitly requested.

## Domain Vocabulary

- Name new identifiers, parameters, test helpers, and user-facing copy with `GLOSSARY.md` terms (avoiding listed `_Avoid_` synonyms such as `Queue` or `Template`). Leave unrelated legacy identifiers untouched unless modifying that area.

## Reading Large Static Assets

- `src/product_studio/static/studio.css` and `src/product_studio/static/studio.js` are large single files; locate sections first with `rg -n "^@media|^function "` before reading slices.
