# Known Issues & Open Questions

Running list of bugs, limitations, and oddities found while building the async
GPU job pipeline and the upload-page rework (PR #8). Last updated 2026-12-07.

> **2026-12-07 prune:** Entries for since-fixed or superseded items were
> removed: the old §1 (PR #8-era fixes from 2026-08-23 — 1.2/1.3 were also
> voided by the #42 sketch removal), the #42 RESOLVED block, 4.1 (tour.js
> lint — CI Prettier has been green on every PR since), 4.6 (the untracked
> backend files are gone from the repo; the clone is clean), §7 (the
> GitHub-identity/SSH notes — the remote is HTTPS via the gh helper and pushes
> work non-interactively), and the fixed §8 entries (8.1, 8.2, 8.5, 8.7–8.9 —
> fixed in PR #45/#47). Section numbers are deliberately NOT renumbered so
> existing cross-references (§3.2, §8.3, …) stay valid; the removed reasoning
> lives in git history and those PRs.

---

## 2. Should fix soon (not strictly blocking)

### 2.1 `pollJob` has no retry
**`frontend/js/upload.js:174`**, and the single result fetch at **`:290`** — medium

One failed poll (502, dropped wifi) rejects the whole promise and discards the
job id, throwing away a result that has already been paid for in GPU time. The
job itself is still alive server-side and the row survives, so the client is
discarding recoverable work.

Fix direction: tolerate N consecutive poll failures before giving up; the job id
is the recovery handle.

### 2.2 The `/jobs/*` endpoints bypass the rate limiter
**`backend/jobs.py:14`** (`job_status`) and **`:65`** (`job_result`) — medium

Neither endpoint calls `rate_limit_retry_after`. `/jobs/<id>/result` is the
expensive one: each hit blocks one of only **4** uWSGI workers on a Modal RPC
plus a full image download. Ownership binding limits who can call it, but does
not limit how often.

This was a deliberate omission when the endpoints were written, on the
assumption that polls were cheap. That assumption holds for `/jobs/<id>` and
does not hold for `/result`.

### 2.3 Download teardown does not confirm the save started
**`frontend/js/upload.js:214`** — medium

The click handler tears down the preview, the link, and (after a grace period)
the blob URL, without any confirmation that the browser actually began the
download. If the download is blocked or cancelled, the image is simply gone and
the user has no way back to it.

Note the grace period already handles the *common* failure mode — revoking the
blob URL in the same tick can abort an in-flight save — so this is about the
blocked-download case specifically.

### 2.4 `predict_cold_start` counts a still-booting job as evidence of warmth
**`backend/app.py:582`** (`predict_cold_start`) — low (cosmetic)

The query takes `MAX(COALESCE(finished_at, created_at))`, so a job created two
seconds ago that is *currently cold-booting* makes the next job look warm. Two
concurrent uploads: the second gets the 20s warm profile for what is really a
cold start, and its progress bar parks near 92% waiting.

Affects only bar pacing, never correctness of the image.

---

## 3. Known limitations (accepted, documented, not bugs)

### 3.1 Duration constants are guesses
**`backend/config.py`** — `cold_estimate_seconds` (default 60) and
`warm_estimate_seconds` (default 30), surfaced in `app.py` as
`COLD_ESTIMATE_SECONDS` / `WARM_ESTIMATE_SECONDS`

These drive the progress bar's pacing and were never calibrated. Tune them from
the `⏱️  upload-endpoint timing` and `⏱️  modal worker timing` lines in the
logs once there is real data — they are config keys now, so no code change.

### 3.2 The Modal spawn/poll path has never run against a live GPU
`modal` is not installed in `backend/.venv` (it is imported lazily and is
production-only), so `spawn()`, `FunctionCall.from_id().get(timeout=0)`, and the
`OutputExpiredError` handling are written to the documented API but have never
executed. **This is the first thing to exercise on a real deploy.**

Partially mitigated: the code review verified the exception behaviour against
modal 1.5.4 source — see §5.1.

### 3.3 A page reload mid-generation does not reconnect
The backend fully supports it (the job row survives in SQLite and is
owner-bound), but the frontend never stashes the job id, so a reload loses the
handle to a job that is still running and still costing GPU time.

Fix direction: `sessionStorage` the job id, check for it on load.

### 3.4 Anonymous jobs are IP-bound
**`backend/helpers.py:37`** (`job_owner`)

Unauthenticated uploads bind the job to `ip:<addr>`. A mobile user handing off
between LTE and wifi mid-generation changes address and gets a 404 on their own
job. Logged-in users are unaffected (bound to `user:<name>`).

### 3.5 Cold starts are predicted, not observed
The Modal worker (`flux_1_kontext_modal.py` — lives in the dev box's
`backend/pipelines/` and is deployed to Modal separately; not in the repo tree
since the #32 refactor) sets `scaledown_window=300`, so wall time is bimodal:
a warm run is inference only, a cold run adds a full FLUX bf16 load onto the
A100. Modal's API cannot report which you are getting — see §5.2 — so warmth is
inferred from our own dispatch history.

Observing it for real requires the worker to publish state into a `modal.Dict`,
which is the same plumbing needed for per-step progress (the deferred "option
D"). If cold-start honesty matters more than step granularity, that is the
argument for pulling it forward.

### 3.6 Multi-file upload is not supported
**`frontend/upload.html`** has no `multiple` attribute on the file input, and
**`frontend/js/upload.js`** reads only `fileInput.files[0]`. Requested during
planning; never built.

This is also the feature that would most justify a frontend library — a keyed
list of rows each with independent status, progress, result, and error is the
first thing here that is genuinely painful in imperative DOM code.

### 3.7 The local inference path is synchronous
`INFERENCE_BACKEND=local` posts to the resident worker (the dev box runs
`flux_1_kontext.py` from `backend/pipelines/`) and gets the PNG back on the
same request, so it returns the image directly like the OpenCV path and
**never creates a job row**. The polling machinery (`/jobs/<id>`, the phase
labels, cold-start prediction) is therefore only exercised with
`INFERENCE_BACKEND=modal`. Worth remembering when smoketesting: the local
backend cannot validate the async path — the smoke suite's modal stub covers
that offline instead (see the §8 note).

Related: that call blocks its request for up to 180s if the worker hangs — the
same shape of problem the Modal path was refactored to avoid, but dev-only.

### 3.8 Local inference needs weights that are not on this machine
`flux_1_kontext.py` loads `~/models/flux1-kontext-dev-Q8_0.gguf`, which does
not exist on the dev box (`~/models` exists now but holds only `qwen4/` for the
llama-server work — checked 2026-12-07). The GPU side is fine — the box has an
**Intel Arc Pro B70** and the venv has the matching `torch 2.12.0+xpu`, and the
worker targets `xpu`, not CUDA. Only the ~12GB quantised checkpoint is missing.

---

## 4. Pre-existing, unrelated to PR #8

### 4.0 The deployed backend layout is flat
`backend/uwsgi` sets `chdir = /srv/memory-illumination` with `module = app`, so
`app.py` is the deploy **root** -- the repo's `backend/` directory does not
exist there. Any code that derives a path by walking *up* from `app.py` is
correct in the repo and wrong in production. This already caused one regression
(`.env` resolving to `/srv`, no `SECRET_KEY`, all four workers dead at import),
now fixed by trying both layouts. Worth checking against any future path logic.

### 4.2 The product tour is disabled and its positioning is fragile
**`frontend/js/upload.js:11-15`** has the tour trigger commented out
("still sandboxing the tooltip UI").

Likely why: `positionTooltip()` at **`frontend/js/tour.js:60-67`** hardcodes a
272px tooltip width and cannot flip or shift when it would overflow. This is
exactly the problem Floating UI (~6KB) exists to solve, and it would pay off
immediately without adopting a framework.

### 4.3 Watermarking is gated (off by default)
**`backend/.config.json`** — `watermark_free_tier: false` (loaded through
`config.py` into `WATERMARK_FREE_TIER` in `app.py`), so free-tier and anonymous
output currently ships **unwatermarked**. The code path is real and verified
(smoke suite): `apply_watermark()` tiles the MI wordmark (rotated 45°,
uniformly spaced, ~35% of the logo's own alpha) over both the synchronous
`/upload-endpoint` path and the async `/jobs/<id>/result` path, gated on
`WATERMARK_AVAILABLE and is_free_tier`. The asset is
`MI_LOGO_wordmark_transparent.png`, tracked in `backend/` beside `app.py` so
the flattened deployed layout finds it (the `frontend/` copy is a repo-layout
fallback). Flipping `watermark_free_tier` to true is the only thing standing
between the site and watermarked free-tier output. A missing asset degrades to
a startup warning + unwatermarked output rather than a 500.

### 4.4 Dead code left in place on purpose
`run_remote_diffusion_workflow` in **`backend/app.py:541`** is superseded for
the request path by `spawn_remote_diffusion()`: `/upload-endpoint` takes the
async branch whenever `INFERENCE_BACKEND=modal`, so the synchronous Modal call
is unreachable. It is kept because the local-inference restoration notes are
written in terms of `run_diffusion_workflow()`; delete both once the local dev
path is either restored or abandoned.

Not dead, despite looking it: `run_diffusion_workflow` /
`run_local_diffusion_workflow` are the live synchronous local-backend path
(§3.7) — `/upload-endpoint` calls them at `upload.py:101` when `use_modal` is
false.

Related: `simplify_for_coloring` remains commented out, and `rembg` is
deliberately not imported because it is absent from both requirements files.

### 4.5 `main.js` is dead code
`frontend/js/main.js` is referenced by **no** HTML page (the only mention is
`package.json`'s npm `"main"` field, which nothing in the browser loads). It
still carried a hardcoded API URL, so it was updated alongside the others for
consistency, but it is not loaded anywhere and is a deletion candidate.

---

## 5. Verified correct — do not re-litigate

Recorded because each of these *looks* wrong on inspection and cost real time to
confirm.

### 5.1 The `except` ordering in `fetch_job_result` is safe
Checked against modal **1.5.4 source**: `poll_function` raises the **builtin**
`TimeoutError`, while `OutputExpiredError` derives from modal's *own*
`exception.TimeoutError`. The two clauses do not shadow each other. Also
confirmed: `poll_function` passes `clear_on_success=False`, so
`/jobs/<id>/result` re-fetching *after* `job_status` already consumed the result
works — which is what makes "Modal is the blob store" viable instead of stashing
bytes in SQLite. And `get(timeout=0)` performs exactly one non-blocking poll.

### 5.2 Modal genuinely cannot distinguish queued from running
`InputStatus` is only `PENDING / SUCCESS / FAILURE / INIT_FAILURE / TERMINATED /
TIMEOUT` — `PENDING` covers both "queued, no container yet" and "actively
denoising". `get_call_graph()` is documented as best-effort and *not* populated
in real time, so it is unfit for polling. This is why §3.5 exists.

### 5.3 Job state has to be in SQLite, not memory
`backend/uwsgi` sets `processes = 4`. The request that polls a job is usually
not the worker that created it, so in-process job state would fail
intermittently. Same reasoning the existing `confirmation_sends` and
`rate_limits` tables already follow.

### 5.4 Tailwind output is current and complete
Every new utility used in `upload.html` is present in the regenerated
`css/output.css`. Note the standing hazard: Tailwind's JIT only generates
classes it saw at build time, so **`npm run build` must be re-run after any
markup change** — this is why `tour.js` injects a plain stylesheet instead of
using Tailwind classes.

### 5.5 The JSON-vs-blob client branch works cross-origin
`Content-Type` is a CORS-safelisted response header, so the client can read it
to tell the 202-with-job-id response from the direct `image/png` response
without extra CORS config. `CORS(app, supports_credentials=True, ...)` at
**`backend/app.py:173`** is app-wide, so the `/jobs/*` routes were already
covered.

### 5.6 The display-utility collision was real and is worked around
Toggling `hidden` on an element that also carries `flex` is a genuine conflict —
both are display utilities, and which wins depends on Tailwind's internal rule
order rather than class-attribute order. The upload form is wrapped in a plain
`#form-view` block specifically so the view switch never relies on that
ordering. Keep that wrapper.

---

### 5.7 Wrangler deploys from disk, not from git
`wrangler.jsonc` sets `assets.directory: "frontend"`, and wrangler uploads what
is on disk. A `.gitignore` entry therefore does **not** keep a generated file
out of a deploy -- `frontend/js/config.js` holding a development API URL would
have shipped to production. `frontend/.assetsignore` (gitignore syntax, must sit
at the root of the assets directory) is what actually excludes it.

Consequence by design: production has no `config.js`, so the page scripts fall
back to the production API and the deferred script tag 404s once per page load.

---

## 6. Design constraints worth remembering

### 6.1 A web page cannot point at the browser's download folder
Explored and rejected during planning. Three hard limits:
- JavaScript **cannot read its own page's request headers**; `User-Agent` is not
  exposed to the document. `navigator.userAgentData` is the actual source, and
  echoing the header back from Flask is a longer path to the same string.
- The OS download **path is unknowable** to a page, and a page cannot render
  anything outside its own viewport, so it can never point at native browser
  chrome.
- Chrome, Edge, Safari, and Firefox all put that control in the **top-right** on
  desktop anyway, so per-browser sniffing buys almost nothing — and the metaphor
  collapses entirely on mobile.

If revisited: a top-right anchored toast with mobile-specific copy gets most of
the value without the fragility, and UA sniffing continues to decay as Chrome's
UA reduction proceeds.

### 6.2 `fetch` cannot report upload progress
This is why the upload leg uses `XMLHttpRequest` and `xhr.upload.onprogress`.
Not a preference — `fetch` has no equivalent with usable browser support.

---

## 8. Found while building the #34 smoke suite (2026-12-06)

The new self-contained smoke suite (`tests/`) exercises the full API against
an isolated backend with stubbed `modal`/`resend`. Building it — and the review
of its PR — surfaced several real bugs, all fixed (PR #45, then PR #47 for the
review findings); those entries are pruned, with the reasoning preserved in
git history and the two PRs. The three gaps below remain open.

### 8.3 The `tier` and `confirm` rate limits are configured but never enforced
`backend/.config.json` defines `tier` (3/600s) and `confirm` (5/300s), and
`app.py` loads them into `RATE_LIMITS` — but `update_subscription_tier()` and
`confirm_email()` never call the rate limiter. Dead configuration. The smoke
suite documents current behavior (`rl_tier_limit_configured_but_not_enforced`)
and will fail, correctly, once enforcement is added.

### 8.4 Malformed `settings` JSON on /upload-endpoint returns 500, not 400
`backend/upload.py` parses `settings` with an unguarded `json.loads()` before
any validation, so `{"settings": "{oops"}` surfaces as a 500 HTML error page.
Should be a 400 with a JSON error body like the other input validation. The
smoke suite pins current behavior and flags the test to flip when fixed.

### 8.6 `periodic_cleanup()` never runs — the jobs table grows unbounded
**`backend/app.py` — `increment_request_count()`** — the "every 100 requests"
counter is a local variable (`request_count = 0; request_count += 1`), so it
never reaches `CLEANUP_INTERVAL` and `db.periodic_cleanup()` is dead code.
Rate-limit rows are still cleaned per request by `rate_limit_retry_after()`'s
own DELETE, but job rows older than `job_retention_seconds` are never deleted.
Open: make the counter persistent (module global or app context) or move
cleanup to a scheduled task.

### Note — the Modal protocol path is now testable offline
§3.2 said the spawn/poll path had never run against a live GPU. It still
hasn't — but `tests/harness.py` now stubs `modal` (behavior switched per
test: done/pending/transient/error/output_expired/function_timeout), so the
202 → poll → result protocol, job ownership, and expiry logic are covered
deterministically in CI-less environments.
