# Known Issues & Open Questions

Running list of bugs, limitations, and oddities found while building the async
GPU job pipeline and the upload-page rework (PR #8). Last updated 2026-11-16. Section 1 is fixed; sections 2-4 are open.

---

## RESOLVED — 2026-11-16

### Issue #42 — Remove sketch functionality
**Resolved by:** Removing the OpenCV sketch conversion code path from `backend/upload.py`,
removing the sketch checkbox from `frontend/upload.html`, and updating all frontend
JavaScript (`upload.js`, `main.js`) to always send `featureB: true`. The coloring page
feature is now the only conversion option. Tests and documentation updated accordingly.

---

## 1. FIXED — 2026-08-23 (was: fix before merging PR #8)

Severity is about user impact, not effort. Items are grouped by whether they
block the current PR, and each links to the code it lives in.

---

## 1. FIXED — 2026-08-23 (was: fix before merging PR #8)

All three are fixed on `upload-progress-and-preview`. Kept here rather than
deleted, because the reasoning is what stops them being reintroduced.

### 1.1 ~~Transient Modal errors are recorded as permanent failures~~ FIXED
**`backend/app.py`** (in `fetch_job_result`) — was high

The bare `except Exception` cannot distinguish "the GPU run failed" from "the
network hiccuped while asking Modal about it". `job_status` then writes that
verdict to SQLite as a *terminal* state, so a momentary blip permanently kills
a job whose image generated successfully. The user is told it failed and the
GPU time is wasted.

**Fixed by** giving `fetch_job_result` a fourth return state, `'transient'`,
distinct from `'error'`. Modal exceptions are now classified: `ConnectionError`,
`ServiceError`, `InternalError`, `InternalFailure`, `ResourceExhaustedError` and
`ClientClosed` are transient (`InternalFailure` is documented by Modal as
explicitly *retriable*); `OutputExpiredError`, `FunctionTimeoutError`,
`RemoteError` and anything the remote function itself raised are terminal. The
classes are resolved by name and cached, so a modal version that renames one
degrades to "not transient" rather than breaking the import.

`job_status` reports a transient failure as still `pending` and leaves the row
untouched so the next poll retries, giving up only past `JOB_MAX_AGE_SECONDS`
(660s — the worker's 600s timeout plus slack), at which point the job genuinely
cannot still be running. `/jobs/<id>/result` returns **503 + Retry-After**
rather than 500 for the same case.

### 1.2 ~~`uploadForm.reset()` silently downgrades the user's style choice~~ FIXED
**`frontend/js/upload.js`** (in `resetToIdle`) — was high

`form.reset()` restores HTML defaults, and the Coloring Page checkbox defaults
to unchecked. So after clicking **Download** or **Try Again**, the next upload
silently routes to the OpenCV sketch path instead of the GPU path. Different
algorithm, materially different output, no warning to the user.

Introduced by the "return to the upload page" behaviour, so it did not exist
before that change.

**Fixed by** replacing `uploadForm.reset()` with `fileInput.value = ""`, which
clears the chosen file without touching the style checkboxes. Regression-tested:
the suite now asserts the checkbox survives both Try Again and Download, and
that `form.reset()` is never called.

### 1.3 ~~`result["flux_sketch"]` is outside the `try`~~ FIXED
**`backend/app.py`** (in `fetch_job_result`) — was medium

A result-shape mismatch raises `KeyError` outside the guarded block. Three
consequences: it escapes as a 500, it leaks the open SQLite connection in
`job_status`, and it leaves the job row `pending` until the client's ~11 minute
ceiling gives up.

**Fixed by** wrapping the payload access in its own `except (KeyError,
TypeError)` guard that returns a terminal `'error'`, and by restructuring
`job_status` to hold its connection in `try/finally` so *no* unexpected raise
can leak it — not just this one.

---

## 2. Should fix soon (not strictly blocking)

### 2.1 `pollJob` has no retry
**`frontend/js/upload.js:169`**, and the single result fetch at **`:259`** — medium

One failed poll (502, dropped wifi) rejects the whole promise and discards the
job id, throwing away a result that has already been paid for in GPU time. The
job itself is still alive server-side and the row survives, so the client is
discarding recoverable work.

Fix direction: tolerate N consecutive poll failures before giving up; the job id
is the recovery handle.

### 2.2 The `/jobs/*` endpoints bypass the rate limiter
**`backend/app.py:1120`** (`job_status`) and **`:1169`** (`job_result`) — medium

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
**`backend/app.py:893`** — low (cosmetic)

The query takes `MAX(COALESCE(finished_at, created_at))`, so a job created two
seconds ago that is *currently cold-booting* makes the next job look warm. Two
concurrent uploads: the second gets the 20s warm profile for what is really a
cold start, and its progress bar parks near 92% waiting.

Affects only bar pacing, never correctness of the image.

---

## 3. Known limitations (accepted, documented, not bugs)

### 3.1 Duration constants are guesses
**`backend/app.py`** — `WARM_ESTIMATE_SECONDS = 20`, `COLD_ESTIMATE_SECONDS = 80`

These drive the progress bar's pacing and were never calibrated. Tune them from
the `⏱️  upload-endpoint timing` and `⏱️  modal worker timing` lines in the
logs once there is real data.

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
**`backend/app.py:916`** (`job_owner`)

Unauthenticated uploads bind the job to `ip:<addr>`. A mobile user handing off
between LTE and wifi mid-generation changes address and gets a 404 on their own
job. Logged-in users are unaffected (bound to `user:<name>`).

### 3.5 Cold starts are predicted, not observed
`flux_1_kontext_modal.py` sets `scaledown_window=300`, so wall time is bimodal:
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

---

### 3.7 The local inference path is synchronous
`INFERENCE_BACKEND=local` posts to the resident worker and gets the PNG back on
the same request, so it returns the image directly like the OpenCV path and
**never creates a job row**. The polling machinery (`/jobs/<id>`, the phase
labels, cold-start prediction) is therefore only exercised with
`INFERENCE_BACKEND=modal`. Worth remembering when smoketesting: the local
backend cannot validate the async path.

Related: that call blocks its request for up to 180s if the worker hangs — the
same shape of problem the Modal path was refactored to avoid, but dev-only.

### 3.8 Local inference needs weights that are not on this machine
`flux_1_kontext.py` loads `~/models/flux1-kontext-dev-Q8_0.gguf`, which does not
exist here (`~/models` is absent). The GPU side is fine — the box has an **Intel
Arc Pro B70** and the venv has the matching `torch 2.12.0+xpu`, and the worker
targets `xpu`, not CUDA. Only the ~12GB quantised checkpoint is missing.

---

## 4. Pre-existing, unrelated to PR #8

### 4.0 The deployed backend layout is flat
`backend/uwsgi` sets `chdir = /srv/memory-illumination` with `module = app`, so
`app.py` is the deploy **root** -- the repo's `backend/` directory does not
exist there. Any code that derives a path by walking *up* from `app.py` is
correct in the repo and wrong in production. This already caused one regression
(`.env` resolving to `/srv`, no `SECRET_KEY`, all four workers dead at import),
now fixed by trying both layouts. Worth checking against any future path logic.

### 4.1 `tour.js` fails the lint workflow
**`frontend/js/tour.js`** does not satisfy Prettier, so `npm run lint` — and
therefore CI — is likely red on `main` already, independent of any recent
change. One `npx prettier --write` fixes it, deliberately left out of PR #8 to
keep that diff clean.

### 4.2 The product tour is disabled and its positioning is fragile
**`frontend/js/upload.js:10-13`** has the tour trigger commented out
("still sandboxing the tooltip UI").

Likely why: `positionTooltip()` at **`frontend/js/tour.js:60-67`** hardcodes a
272px tooltip width and cannot flip or shift when it would overflow. This is
exactly the problem Floating UI (~6KB) exists to solve, and it would pay off
immediately without adopting a framework.

### 4.3 Watermarking is gated (off by default)
**`backend/app.py`** — `WATERMARK_FREE_TIER = False`, so free-tier and anonymous
output currently ships **unwatermarked**. The code path is now real and verified:
`apply_watermark()` tiles the MI wordmark (rotated 45°, uniformly spaced, ~35%
of the logo's own alpha) over both the synchronous `/upload-endpoint` path and
the async `/jobs/<id>/result` path, gated on `WATERMARK_AVAILABLE and
is_free_tier`. The asset is `MI_LOGO_wordmark_transparent.png`, now tracked in
`backend/` beside `app.py` so the flattened deployed layout finds it (the
`frontend/` copy is a repo-layout fallback). Flipping `WATERMARK_FREE_TIER` to
True is the only thing standing between the site and watermarked free-tier
output. A missing asset degrades to a startup warning + unwatermarked output
rather than a 500.

### 4.4 Dead code left in place on purpose
`run_diffusion_workflow` / `run_remote_diffusion_workflow` in
**`backend/app.py:846+`** are no longer reachable from any route — the request
path now uses `spawn_remote_diffusion`. They are kept because the commented-out
local-inference restoration notes are written in terms of them. Delete both once
the local dev path is either restored or abandoned.

Related: `simplify_for_coloring` and `run_local_diffusion_workflow` are
commented out, and `rembg` is deliberately not imported because it is absent
from both requirements files.

### 4.5 `main.js` is dead code
`frontend/js/main.js` is referenced by **no** HTML page. It still carried a
hardcoded API URL, so it was updated alongside the others for consistency, but
it is not loaded anywhere and is a deletion candidate.

### 4.6 Untracked files in `backend/`
`flux_2_klein.py` and `test_client.py` are untracked and were deliberately left
out of the PR #8 commit. They show up as "2 uncommitted changes" warnings on
every `gh pr` command.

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
**`backend/app.py:48`** is app-wide, so the new `/jobs/*` routes were already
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

## 7. Local tooling notes

### 7.1 `gh` uses SSH for git operations
`gh auth status` reports "Git operations protocol: ssh", so only the **API** goes
through the token. `git fetch` / `git push` from a non-interactive shell still
need `SSH_AUTH_SOCK`, and no agent is exported there — the sockets live under
`~/.ssh/agent/` with randomized names. `gh auth setup-git` would route git over
HTTPS and make both use one mechanism.

### 7.2 Two GitHub identities exist on this machine
The SSH key is `memoryillumination@gmail.com` (repo owner, push access). `gh`
was initially authenticated as `Akcl7777`, which has **pull-only** access and
therefore could not open a PR. Since resolved by re-authenticating as
`memoryillumination`, but the mismatch is easy to reintroduce.

---

## 8. Found while building the #34 smoke suite (2026-12-06)

The new self-contained smoke suite (`tests/`) exercises the full API against
an isolated backend with stubbed `modal`/`resend`. Building it surfaced two
real bugs (fixed in the #34 PR) and documents three remaining gaps.

### 8.1 ~~Wrong-password login returned 500, skipped rate-limit recording, and leaked a DB connection~~ FIXED
**`backend/auth/routes.py` — `login()`** — `ph.verify()` *raises*
`VerifyMismatchError` on a wrong password; it does not return `False`. The
exception escaped the route's 401 branch, so every wrong-password login
returned a generic 500. Two knock-on effects: the failure-recording call in
the `else` branch never ran, meaning **wrong passwords for existing accounts
never counted toward the login rate limit** (brute-force protection only ever
covered nonexistent accounts), and the DB connection was never closed — the
uncommitted rate-limit `DELETE` held the SQLite write lock, stalling other
writers with "database is locked". Fixed by catching `VerifyMismatchError`
into a `password_ok` flag and moving `conn.close()` into a `finally`.

### 8.2 ~~Resend webhook suppression never worked — two stacked bugs~~ FIXED
**`backend/auth/routes.py` — `resend_webhook()`** and **`backend/app.py` —
`verify_webhook_signature()`** — the suppression path had two independent bugs:

1. **Signature check 500'd on every request.** The payload was read with
   `request.get_data(as_text=True)` (a `str`), then the verifier computed
   `f"{id}.{ts}.".encode() + payload` → `TypeError: can't concat str to bytes`.
   Fixed by reading raw bytes.
2. **The handler parsed a payload shape Resend never sends.** It read a
   top-level `email` field, but real events nest the recipient under `data.to`
   (an array; one recipient per event). Even after fix 1, every real
   bounce/complaint would "suppress" the empty string instead of the address.
   Fixed to parse `data.to` (with `data.bounce.message` as the detail); an
   event without recipients is now a no-op.

Net effect before the fix: **bounce/complaint suppression never worked at
all** — suppressed addresses kept receiving confirmation emails. (No junk
`''` suppression rows accumulated in production, because bug 1 500'd every
request before suppression ran.) Also hardened: a non-ASCII `svix-signature`
header value raised `TypeError` inside `compare_digest` → unauthenticated 500;
now rejected as 401. The smoke suite's webhook tests use the real Resend
payload shape — an earlier version matched the handler's wrong expectations,
i.e. pinned the bug instead of the contract.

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

### 8.5 ~~The connection-leak shape of 8.1 exists in more places~~ FIXED (issue #46 follow-up)
The sweep is done. `register()`, `resend_confirmation()`,
`update_subscription_tier()` and `complete_tour()` (found during the sweep —
its `except` branch also returned without closing) all close in `finally`
now, as does `confirm_email()` — whose `SignatureExpired`/`BadSignature`/
`Exception` handlers returned without closing, leaking one connection per
invalid confirm-link click — and `backend/jobs.py`'s `job_result()` (now
try/finally around `load_job()`, mirroring its sibling `job_status()`).

### 8.6 `periodic_cleanup()` never runs — the jobs table grows unbounded
**`backend/app.py` — `increment_request_count()`** — the "every 100 requests"
counter is a local variable (`request_count = 0; request_count += 1`), so it
never reaches `CLEANUP_INTERVAL` and `db.periodic_cleanup()` is dead code.
Rate-limit rows are still cleaned per request by `rate_limit_retry_after()`'s
own DELETE, but job rows older than `job_retention_seconds` are never deleted.
Open: make the counter persistent (module global or app context) or move
cleanup to a scheduled task.

### 8.7 ~~`/webhooks/resend` returned 200 even when suppression failed~~ FIXED (issue #46 follow-up)
If `suppress_email` raised (e.g. `database is locked`), the handler logged
and fell through to `return "ok", 200` — telling Resend the event was
handled, so the bounce/complaint was silently dropped exactly when the DB
was contended (and the connection leaked). Now returns 500 on failure so
Resend retries, with a `finally` close. Regression-tested by holding a write
lock on the DB (`BEGIN IMMEDIATE` from the test process) so the INSERT hits
SQLITE_BUSY and the route must 5xx.

### 8.8 ~~Login caught only `VerifyMismatchError`~~ FIXED (issue #46 follow-up)
A malformed/stale stored hash raises `InvalidHashError` — a `ValueError`
subclass, *not* an `Argon2Error` — which escaped to the outer handler: 500
and no rate-limit failure record, i.e. the brute-force hole of 8.1 with a
narrower trigger. Now catches `(VerifyMismatchError, InvalidHashError)` →
401 + recorded. Regression-tested by corrupting a user's hash directly.

### 8.9 Harness fidelity gaps (test-side) FIXED (issue #46 follow-up)
`container_idle_timeout` was hardcoded to 270 instead of mirroring
`config.py`'s `config.get('container_idle_timeout', 270)` — silent
divergence if the key is ever set; now reads the patched config.
`new_user()`'s docstring claimed it cleared only the register bucket; it
clears ALL buckets — docstring corrected, and the ordering trap documented
at the one test that mixes user creation with rate-limit assertions.
Residual (accepted): the cold-start test computes its expectation just
before the upload, so a job aging across the `CONTAINER_IDLE_TIMEOUT`
boundary between the two reads could flip the prediction — unreachable in a
1–2 min suite run (no job lives that long).

### Note — the Modal protocol path is now testable offline
§3.2 said the spawn/poll path had never run against a live GPU. It still
hasn't — but `tests/harness.py` now stubs `modal` (behavior switched per
test: done/pending/transient/error/output_expired/function_timeout), so the
202 → poll → result protocol, job ownership, and expiry logic are covered
deterministically in CI-less environments.
