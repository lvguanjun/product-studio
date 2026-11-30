Status: accepted

# In-Process Upstream Rate-Limit Gate for Multi-Browser Batches

We keep **Batch** orchestration in the browser over synchronous `POST /api/generate` calls and add a single-process, in-memory upstream gate in the FastAPI backend to coordinate concurrent browsers sharing one OpenAI API key (such as Tier 1 / Build `$5` limits). The gate enforces a global concurrency cap (default `4`), a 60-second sliding-window IPM throttle (default `15 IPM`, `0` to disable), and a shared cooldown plus automatic retry (default `3` retries, configurable via `.env`) for retryable upstream `429` and `503` responses, while keeping all upstream limit controls in `.env` rather than **Global Defaults** or UI settings.

## Considered Options

- **Server-side persistent async job queue (`job_id` + polling/SSE)**: survives tab closure and shares batch progress across browsers, but changes the **Batch** domain model, adds persistent job state and reconciliation complexity, and is unnecessary for a single-process local studio.
- **Multi-process/external rate-limit coordination (Redis or SQLite locks)**: scales across multiple workers or containers, but introduces infrastructure or lock contention when deployment runs a single `uvicorn` process.
- **Exposing server upstream limits in Global Defaults UI**: puts every knob in one drawer, but conflates per-browser **Batch** parallelism (`concurrency`, `1–4`) with deployment-level API key tier limits that belong alongside budget variables in `.env`.
- **Automatic retries on `504` timeouts, `500`/`502`, or network drops**: recovers transient upstream errors automatically, but image generation is non-idempotent and retrying ambiguous failures risks double-billing the same **Source Image**.
- **In-flight balance reservation before calling upstream**: tightens monthly budget enforcement under concurrency, but adds reservation/release bookkeeping across retries and estimate-vs-actual reconciliation; re-checking the balance after acquiring a gate slot bounds worst-case overshoot to at most the in-flight concurrency cap.
- **Client-disconnect cancellation while queued and live queue/cooldown UI telemetry**: avoids holding queue slots for closed tabs and displays live wait states, but requires request-disconnect polling loops and frontend status polling/SSE that outweigh the benefit for small batches.

## Consequences

- **Two-layer concurrency with predictable defaults**: browser **Global Defaults** keep `concurrency` (`1–4`, default `2`) for per-tab pacing, while the backend gate defaults to `4` concurrent upstream calls and `15 IPM` (sliding 60-second window) so single-browser settings up to `4` work immediately while multi-browser bursts serialize smoothly without hammering Tier 1 (`20 IPM`) limits.
- **Shared cooldown without duplicate billing**: on upstream `429` or `503`, the gate honors `Retry-After` / rate-limit reset headers (falling back to jittered exponential backoff capped at default `30s`, configurable via `.env`) and pauses all waiting requests until the shared cooldown expires; `429` responses carrying `insufficient_quota` fail fast without retry or cooldown, and ambiguous errors (`504`, `500`, `502`, transport errors) fail immediately for manual retry.
- **Bounded queue wait and re-checked balance**: each request caps total time spent waiting for slots and cooldowns (default `90s`, excluding the `180s` upstream generation timeout) and returns `429` if exceeded; the backend checks balance both on entry and again after acquiring a gate slot before dispatching to OpenAI.
- **Minimal frontend surface**: browser **Batch** cards stay on the existing running state while the backend queues or retries, with only the final `429` error message enhanced to show the suggested retry wait when retries are exhausted (and distinguish `insufficient_quota` billing exhaustion from rate limits).
