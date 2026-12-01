Status: accepted

# Backend HEIC Decoding and Stateless Preview Transcoding

We support `.heic` and `.heif` **Source Images** by decoding them on the backend with `pillow-heif`, extending the silent preprocessing pipeline from ADR-0004 to normalize primary-frame selection, EXIF/HEIF orientation, and embedded ICC color profiles (such as Display P3) to standard sRGB before transparency flattening, `2048px` capping, and JPEG encoding. Because Chrome, Edge, and Firefox cannot natively render HEIC images, we add a stateless `POST /api/preview` endpoint that transcodes `.heic`/`.heif` **Source Images** into browser-renderable JPEG previews (`1200px` max edge, quality 85) for **Batch** cards and the compare modal without persisting anything to `OUTPUT_DIR` or managing a temporary upload store, while `POST /api/generate` continues to accept the original **Source Image** directly and **Product Image** exports remain `PNG / JPG / WEBP`.

## Considered Options

- **Client-side WASM transcoding (`libheif-js` / `heic2any`)**: avoids backend decoding dependencies, but bundles multi-megabyte WASM assets into the static vanilla-JS frontend, slows multi-file imports, lags newer iOS HEIC encodings, and leaves direct `POST /api/generate` callers unable to upload `.heic`.
- **Server-side temporary upload staging (`POST /api/uploads`)**: transfers each HEIC file only once before preview and generation, but introduces temporary disk storage, cleanup/GC lifecycles, restart-invalidated upload IDs, and stateful coupling between preview and generation.
- **Backend decode without non-Safari preview (or Safari-only native preview branch)**: reduces backend endpoints or requests on Safari, but degrades card/compare UX on Chrome/Edge/Firefox or splits browser rendering paths with inconsistent color and EXIF handling across platforms.
- **Skip ICC-to-sRGB conversion**: simplifies preprocessing by calling `convert("RGB")` directly, but leaves wide-gamut iPhone Display P3 photos desaturated or color-shifted when passed to image-edit models and standard sRGB displays.

## Consequences

- **Zero frontend build tooling and cross-browser parity**: the static frontend remains dependency-free and routes all `.heic`/`.heif` **Source Images** through the same async bounded-concurrency preview path (`AbortController` cancellation on removal/clear, non-blocking generation, graceful placeholder fallback on decode error, and single-image compare modal fallback when preview is unavailable).
- **Stateless API and clean container builds**: `POST /api/preview` persists nothing to `OUTPUT_DIR` (beyond standard ASGI multipart request handling) and reuses existing Basic Auth middleware, `POST /api/generate` remains self-contained at full `2048px`/JPEG 95 input quality, and `pillow-heif` ships prebuilt wheels for both `linux/amd64` and `linux/arm64` without extra system packages in `Dockerfile`.
- **Double transfer for generated HEIC files**: a generated HEIC **Source Image** is uploaded once for preview and once for generation, an acceptable trade-off for a local-first/LAN studio where HEIC files are typically 1–4 MB.
