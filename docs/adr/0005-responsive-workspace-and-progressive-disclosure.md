Status: accepted

# Progressive Prompt Disclosure and Mobile Workspace Shell

We unify desktop and mobile information architecture around progressive disclosure—keeping **Scene Preset** selection and **Source Image** upload above the fold while collapsing the raw prompt editor by default—and replace stacked sticky bars on mobile (`<= 768px`) with a single-row compact header, a horizontal-scroll **Scene Preset** rail, a 2-column **History** grid, full-screen preview modal, bottom sheets for settings/balance, and a bottom action dock dedicated to primary **Batch** generation and export actions. We deliberately keep mobile **Batch Export** on single-image direct download and **ZIP Export** per ADR-0003 rather than introducing Web Share or custom in-app WebView workarounds.

## Considered Options

- **Desktop-only preservation with CSS-only mobile tweaks**: minimizes desktop churn, but leaves the raw 500-character English prompt crowding the desktop first screen and fails to eliminate the 310px+ double-sticky header/toolbar stack on phones.
- **Mobile bottom navigation tabs (`Batch` / `History`) instead of a bottom action dock**: matches generic mobile apps, but forces frequent batch generation and export buttons back into the scrolling document flow or creates competing stacked bottom bars.
- **Remembering prompt editor expansion in `localStorage`**: preserves an open editor across reloads, but reintroduces first-screen clutter on subsequent sessions when most runs only pick a **Scene Preset** and upload **Source Images**.
- **2×2 grid or dropdown picker for mobile Scene Presets**: either consumes ~120px of vertical above-the-fold space (2×2 grid) or adds an extra tap for every switch (dropdown), whereas a single-row horizontal snap rail keeps presets one tap away in ~68px.

## Consequences

- **Single source of truth for primary actions on mobile**: when a **Batch** is non-empty on `<= 768px`, the in-flow toolbar shows progress, cost estimate, secondary actions (retry failed, clear), and the scrollable inspect bar, while the fixed bottom action dock owns generate/stop and **Batch Export**; toasts offset above the dock.
- **Safe collapsed prompt editing**: the prompt editor always starts collapsed on fresh page loads, surfaces a modified badge on its summary row when edited, and auto-expands and focuses the textarea if generation is blocked by an empty prompt.
- **Native-feeling mobile overlays and touch ergonomics**: `#compareModal` runs as a `100dvh` full-viewport inspector with bottom thumb navigation/download, `#advancedDrawer` and `#balancePopover` become bottom sheets (`<= 85dvh`), body scrolling locks while overlays are open, and mobile form controls use `16px` font size with `viewport-fit=cover` safe-area insets.
- **Target and export boundaries**: targets iOS Safari and Android Chrome/Edge (`360–430px` portrait primary) without WeChat/DingTalk WebView hacks; **Batch** cards keep side-by-side **Source Image** / **Product Image** comparison while **History** switches to a 2-column grid on mobile.
