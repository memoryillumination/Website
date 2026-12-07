"""
MemoryIllumination smoke test suite (issue #34).

Self-contained: bootstraps an isolated backend (throwaway copy of backend/,
fresh SQLite DB, stubbed `modal` + `resend`, watermarking enabled in the
throwaway config) and runs the whole suite against it. No pre-running
server, no Modal credentials, no email provider, no network egress needed.

Usage:
    python tests/smoke_test.py            # from anywhere; exits 0 on success

Categories (mirroring issue #34):
    Authentication        register / confirmation flow / login / logout /
                          resend / email suppression
    Job Management        async upload (202), status polling, result
                          retrieval, owner isolation, timeout/expiration
    Rate Limiting         register / login / upload / GPU upload / resend
                          limits at production values, smoke-user bypass
    Tier Management       admin-key gating, tier changes, free-vs-paid
                          watermark behavior
    Error Handling        invalid images, missing fields, oversized images,
                          malformed payloads, webhook signature handling
    Auth Middleware       protected-route access without / with expired /
                          invalid tokens, anonymous uploads

Known gaps documented by tests (see ISSUES.md section 8):
    * Password reset is not implemented (tracked by ticket #12) — the test
      for it is marked skipped, not missing.
    * The 'tier' and 'confirm' rate limits are configured but never
      enforced; the suite documents current behavior.
    * Malformed `settings` JSON on /upload-endpoint returns 500 instead of
      400 (unguarded json.loads); the test asserts current behavior.
"""
import hashlib
import json
import os
import sqlite3
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import (  # noqa: E402
    Harness,
    Skip,
    make_oversized_png,
    random_string,
    sign_webhook_payload,
)

TEST_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_image.png")


def _upload_image(h, session, feature_b=True):
    """Upload the repo test image when present, else the small stub PNG."""
    if os.path.exists(TEST_IMAGE):
        return h.upload(session, image_path=TEST_IMAGE, feature_b=feature_b)
    return h.upload(session, image_path=h.stub_result_png, feature_b=feature_b)


def _register_only(h, prefix="confirm"):
    """Register a user but do NOT confirm; returns the email."""
    email = f"{prefix}-{random_string(8)}@example.com"
    r = requests.post(
        h.url("/register"),
        json={"username": email, "password": h.default_password},
        timeout=15,
    )
    assert r.status_code == 201, f"register failed: {r.status_code} {r.text}"
    return email


# ===========================================================================
# Authentication
# ===========================================================================

def auth_register_creates_user(h):
    email = _register_only(h, prefix="reg")
    user = h.get_user(email)
    assert user is not None, "user row not created"
    assert user["is_active"] == 0, "new user should be inactive until confirmed"
    assert user["subscription_tier_id"] == 1, "new user should default to free tier"
    assert h.count_confirmation_sends(email) == 1, "no confirmation send recorded"
    entries = h.resend_entries()
    assert any(e["to"] == [email] for e in entries), "confirmation email not queued"


def auth_register_normalizes_and_responds_identically(h):
    # Registration must not leak whether an address exists: same 201 body
    # for new and duplicate addresses.
    email = f"DUP-{random_string(6)}@Example.com"  # mixed case on purpose
    r1 = requests.post(h.url("/register"), json={"username": email, "password": h.default_password}, timeout=15)
    assert r1.status_code == 201
    body1 = r1.json()
    assert h.get_user(email.lower()) is not None, "username not lowercased"

    r2 = requests.post(h.url("/register"), json={"username": email.lower(), "password": h.default_password}, timeout=15)
    assert r2.status_code == 201
    assert r2.json() == body1, "duplicate registration response differs"


def auth_register_validation(h):
    cases = [
        ({"username": "not-an-email", "password": "longenough1"}, "invalid email"),
        ({"username": "a@b.co", "password": "short"}, "short password"),
        ({"username": "a@b.co"}, "missing password"),
        ({"password": "longenough1"}, "missing username"),
        ({}, "empty body"),
    ]
    for payload, label in cases:
        r = requests.post(h.url("/register"), json=payload, timeout=15)
        assert r.status_code == 400, f"{label}: expected 400, got {r.status_code}"
        assert "error" in r.json(), f"{label}: no error body"


def auth_login_blocked_before_confirmation(h):
    email = _register_only(h)
    r = requests.post(
        h.url("/login"), json={"username": email, "password": h.default_password}, timeout=15
    )
    assert r.status_code == 401, r.text
    assert "confirm your email" in r.json()["error"].lower()


def auth_confirm_activates_account(h):
    email = _register_only(h)
    assert h.get_user(email)["is_active"] == 0
    r = requests.get(h.url(f"/confirm/{h.confirm_token(email)}"), timeout=15)
    assert r.status_code == 200
    assert "Your account is now active" in r.text
    assert h.get_user(email)["is_active"] == 1
    # and login works afterwards
    h.login_session(email)


def auth_confirm_twice_says_already_confirmed(h):
    email = _register_only(h)
    requests.get(h.url(f"/confirm/{h.confirm_token(email)}"), timeout=15)
    r = requests.get(h.url(f"/confirm/{h.confirm_token(email)}"), timeout=15)
    assert r.status_code == 200
    assert "already been confirmed" in r.text


def auth_confirm_garbage_token(h):
    r = requests.get(h.url("/confirm/this-is-not-a-real-token"), timeout=15)
    assert r.status_code == 200, "bad token should render a friendly page, not 5xx"
    assert "invalid" in r.text.lower()


def auth_confirm_expired_token(h):
    email = _register_only(h)
    # Backdated past the 1h max_age the server enforces.
    r = requests.get(h.url(f"/confirm/{h.confirm_token(email, age_seconds=7200)}"), timeout=15)
    assert r.status_code == 200
    assert "expired" in r.text.lower()
    assert h.get_user(email)["is_active"] == 0, "expired token must not activate"


def auth_login_sets_session_cookie(h):
    email, password, _ = h.new_user()
    r = requests.post(
        h.url("/login"), json={"username": email, "password": password}, timeout=15
    )
    assert r.status_code == 200
    sc = r.raw.headers.get("Set-Cookie", "")
    assert "session=" in sc, f"no session cookie: {sc!r}"
    assert "HttpOnly" in sc
    assert "SameSite=Lax" in sc
    assert "Max-Age=604800" in sc


def auth_login_wrong_password(h):
    email, _, _ = h.new_user()
    r = requests.post(
        h.url("/login"), json={"username": email, "password": "wrong-password-1"}, timeout=15
    )
    assert r.status_code == 401, f"wrong password must be 401, got {r.status_code}: {r.text}"
    assert r.json()["error"] == "Invalid email or password."
    # Regression cover: the old VerifyMismatchError leak made failed logins
    # skip the rate-limit record entirely (brute-force hole on known accounts).
    assert h.rate_bucket_hits("login") >= 1, "failed login was not recorded against the rate limiter"


def auth_login_no_existence_leak(h):
    # Existing vs nonexistent account: identical status AND body on wrong
    # password, so login can't be used to enumerate accounts.
    email, _, _ = h.new_user()
    r_existing = requests.post(
        h.url("/login"), json={"username": email, "password": "wrong-password-1"}, timeout=15
    )
    r_ghost = requests.post(
        h.url("/login"),
        json={"username": f"ghost-{random_string(6)}@example.com", "password": "wrong-password-1"},
        timeout=15,
    )
    assert r_existing.status_code == 401
    assert r_ghost.status_code == 401
    assert r_existing.json() == r_ghost.json(), "login responses differ — account enumeration leak"


def auth_login_malformed_hash_rejected(h):
    # Regression for the narrow argon2 catch: a malformed stored hash raises
    # InvalidHashError (a ValueError subclass, not an Argon2Error). Pre-fix
    # it escaped to a 500 that also skipped the rate-limit failure record.
    email, _, _ = h.new_user()
    conn = h.db()
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE username = ?",
        ("not-a-valid-hash", email),
    )
    conn.commit()
    conn.close()
    wrong_pw = h.default_password + "x"  # real password + 1 char: wrong, still ≥8 chars
    r = requests.post(
        h.url("/login"), json={"username": email, "password": wrong_pw}, timeout=15
    )
    assert r.status_code == 401, f"malformed hash -> {r.status_code}, want 401"
    assert h.rate_bucket_hits("login") >= 1, "verify failure not recorded against the limiter"


def auth_login_invalid_email_format(h):
    r = requests.post(h.url("/login"), json={"username": "nope", "password": "longenough1"}, timeout=15)
    assert r.status_code == 400


def auth_resend_confirmation(h):
    email = _register_only(h, prefix="resend")
    before = h.count_confirmation_sends(email)
    r = requests.post(h.url("/resend-confirmation"), json={"username": email}, timeout=15)
    assert r.status_code == 200
    assert h.count_confirmation_sends(email) == before + 1, "resend did not queue another email"
    sent = [e for e in h.resend_entries() if e["to"] == [email]]
    assert len(sent) >= 2, "second email not recorded by stub"


def auth_resend_does_not_enumerate(h):
    r_ghost = requests.post(h.url("/resend-confirmation"), json={"username": "ghost@example.com"}, timeout=15)
    assert r_ghost.status_code == 200
    assert h.count_confirmation_sends("ghost@example.com") == 0

    email = _register_only(h, prefix="resend2")
    r_real = requests.post(h.url("/resend-confirmation"), json={"username": email}, timeout=15)
    assert r_real.status_code == 200
    assert r_ghost.json() == r_real.json(), "responses differ — account enumeration leak"


def auth_logout_clears_cookie(h):
    _, _, session = h.new_user()
    assert session.post(h.url("/tour-complete"), timeout=15).status_code == 200
    r = session.post(h.url("/logout"), timeout=15)
    assert r.status_code == 200
    assert "session=" in r.raw.headers.get("Set-Cookie", ""), "logout did not clear the cookie"
    # requests drops max-age=0 cookies, so the same session is now anonymous
    assert session.post(h.url("/tour-complete"), timeout=15).status_code == 401


def auth_suppressed_email_gets_no_confirmation(h):
    email = f"suppressed-{random_string(8)}@example.com"
    h.suppress_email(email)
    entries_before = len(h.resend_entries())
    r = requests.post(
        h.url("/register"), json={"username": email, "password": h.default_password}, timeout=15
    )
    assert r.status_code == 201, "suppressed registration must still return the generic 201"
    assert h.get_user(email) is not None, "account should still be created"
    assert h.count_confirmation_sends(email) == 0, "suppressed address must not be mailed"
    assert len(h.resend_entries()) == entries_before, "stub recorded an email for a suppressed address"


def auth_password_reset(h):
    raise Skip("password reset endpoint not implemented yet — tracked by ticket #12")


# ===========================================================================
# Job Management
# ===========================================================================

def jobs_upload_creates_async_job(h):
    email, _, session = h.new_user()
    expected_cold = h.predicted_cold_start()
    r = _upload_image(h, session, feature_b=True)
    assert r.status_code == 202, f"expected 202 job dispatch, got {r.status_code}: {r.text}"
    body = r.json()
    assert "job_id" in body
    assert body["cold_start"] == expected_cold, "cold_start prediction mismatch"
    expected_estimate = h._cfg.get("cold_estimate_seconds" if expected_cold else "warm_estimate_seconds", 60 if expected_cold else 30)
    assert body["estimate_seconds"] == expected_estimate

    row = h.get_job(body["job_id"])
    assert row is not None, "job row not created"
    assert row["owner"] == f"user:{email}", f"job bound to {row['owner']!r}, not the uploader"
    assert row["status"] == "pending"
    assert row["is_free_tier"] == 1


def jobs_poll_reports_pending_with_phase(h):
    _, _, session = h.new_user()
    h.set_behavior("pending")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        r = session.get(h.url(f"/jobs/{job_id}"), timeout=15)
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "pending"
        assert body["phase"] in ("warming", "generating"), f"unexpected phase {body.get('phase')!r}"
        assert body["elapsed"] >= 0
        assert "estimate_seconds" in body
    finally:
        h.set_behavior("done")


def jobs_completes_and_returns_watermarked_png(h):
    _, _, session = h.new_user()
    h.set_behavior("done")
    r = h.upload(session, image_path=h.stub_result_png)
    job_id = r.json()["job_id"]

    r, body = h.poll_job(session, job_id)
    assert body["status"] == "done"
    assert h.get_job(job_id)["status"] == "done", "job row not finalized in DB"

    res = h.get_result(session, job_id)
    assert res.status_code == 200, res.text
    assert "image/png" in res.headers.get("Content-Type", "")
    assert res.content[:4] == b"\x89PNG", "result is not a PNG"
    # Free tier => watermark applied => bytes must differ from worker output.
    assert hashlib.sha256(res.content).hexdigest() != h.stub_result_sha(), \
        "free-tier result is byte-identical to the un-watermarked worker output"


def jobs_result_before_ready_returns_409(h):
    _, _, session = h.new_user()
    h.set_behavior("pending")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        job_id = r.json()["job_id"]
        res = h.get_result(session, job_id)
        assert res.status_code == 409, f"expected 409 while pending, got {res.status_code}"
        assert "error" in res.json()
    finally:
        h.set_behavior("done")


def jobs_result_transient_failure_returns_503(h):
    _, _, session = h.new_user()
    h.set_behavior("transient")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        job_id = r.json()["job_id"]
        res = h.get_result(session, job_id)
        assert res.status_code == 503, f"expected 503 on transient failure, got {res.status_code}"
        assert res.headers.get("Retry-After"), "missing Retry-After on 503"
    finally:
        h.set_behavior("done")


def jobs_result_failed_job_returns_500(h):
    _, _, session = h.new_user()
    h.set_behavior("error")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        job_id = r.json()["job_id"]
        res = h.get_result(session, job_id)
        assert res.status_code == 500, f"expected 500 on job error, got {res.status_code}"
        assert "error" in res.json()
    finally:
        h.set_behavior("done")


def jobs_result_expired_output_returns_500(h):
    _, _, session = h.new_user()
    h.set_behavior("output_expired")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        job_id = r.json()["job_id"]
        res = h.get_result(session, job_id)
        assert res.status_code == 500
        assert "expired" in res.json()["error"].lower()
    finally:
        h.set_behavior("done")


def jobs_result_worker_timeout_returns_500(h):
    _, _, session = h.new_user()
    h.set_behavior("function_timeout")
    try:
        r = h.upload(session, image_path=h.stub_result_png)
        job_id = r.json()["job_id"]
        res = h.get_result(session, job_id)
        assert res.status_code == 500
        assert "too long" in res.json()["error"].lower()
    finally:
        h.set_behavior("done")


def jobs_owner_isolation(h):
    email_a, _, sa = h.new_user(prefix="ownera")
    email_b, _, sb = h.new_user(prefix="ownerb")
    r = h.upload(sa, image_path=h.stub_result_png)
    job_id = r.json()["job_id"]

    # Another user must not see the job at all (404, not 403 — no existence leak)
    assert sb.get(h.url(f"/jobs/{job_id}"), timeout=15).status_code == 404
    assert sb.get(h.url(f"/jobs/{job_id}/result"), timeout=15).status_code == 404
    # Anonymous callers are bound to their IP, so also 404
    assert requests.get(h.url(f"/jobs/{job_id}"), timeout=15).status_code == 404
    # The owner still can
    assert sa.get(h.url(f"/jobs/{job_id}"), timeout=15).status_code == 200


def jobs_unknown_id_returns_404(h):
    bogus = "f" * 32
    assert requests.get(h.url(f"/jobs/{bogus}"), timeout=15).status_code == 404
    assert requests.get(h.url(f"/jobs/{bogus}/result"), timeout=15).status_code == 404


def jobs_stale_transient_job_expires(h):
    # A pending job whose transient-fetch age exceeds job_max_age_seconds is
    # finalized as an error instead of staying pending forever.
    email, _, session = h.new_user()
    job_id = "stale-" + random_string(8)
    h.insert_job(job_id, owner=f"user:{email}", status="pending",
                 created_at=int(time.time()) - (h.job_max_age + 60))
    h.set_behavior("transient")
    try:
        r = session.get(h.url(f"/jobs/{job_id}"), timeout=15)
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "error", f"stale job should expire, got {body}"
        assert "Lost contact" in body.get("error", "")
    finally:
        h.set_behavior("done")
    assert h.get_job(job_id)["status"] == "error", "expiry not persisted"


def jobs_failed_status_includes_error(h):
    email, _, session = h.new_user()
    job_id = "failed-" + random_string(8)
    h.insert_job(job_id, owner=f"user:{email}", status="error", error="stub failure")
    r = session.get(h.url(f"/jobs/{job_id}"), timeout=15)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "error"
    assert body["error"] == "stub failure"


# ===========================================================================
# Rate Limiting (production limits from .config.json; buckets cleared per test)
# ===========================================================================

def rl_register_limit(h):
    limit, _ = h.rate_limit("register")
    h.clear_rate_buckets()
    for i in range(limit):
        email = f"rlreg{i}-{random_string(6)}@example.com"
        r = requests.post(h.url("/register"), json={"username": email, "password": h.default_password}, timeout=15)
        assert r.status_code == 201, f"register {i + 1}/{limit} -> {r.status_code}"
    r = requests.post(
        h.url("/register"),
        json={"username": f"rlregx-{random_string(6)}@example.com", "password": h.default_password},
        timeout=15,
    )
    assert r.status_code == 429, f"register {limit + 1} should be limited, got {r.status_code}"
    assert int(r.headers.get("Retry-After", 0)) > 0, "429 without Retry-After"


def rl_login_limit_counts_only_failures(h):
    limit, _ = h.rate_limit("login")
    # Create the existing-account user FIRST: new_user() clears rate buckets,
    # which would wipe the failures accumulated below.
    email, _, _ = h.new_user()
    h.clear_rate_buckets()
    # Successful logins must never consume quota (no legitimate lockout).
    h.smoke_session()
    h.smoke_session()
    assert h.rate_bucket_hits("login") == 0, "successful login recorded a rate-limit hit"

    for i in range(limit - 1):
        r = requests.post(
            h.url("/login"),
            json={"username": f"ghost{i}@example.com", "password": "wrong-password"},
            timeout=15,
        )
        assert r.status_code == 401, f"failed login {i + 1}/{limit} -> {r.status_code}"

    # One failure against an EXISTING account: this is the path the pre-fix
    # VerifyMismatchError leak skipped, so it doubles as regression cover
    # for the brute-force hole inside the limiter test.
    r = requests.post(
        h.url("/login"), json={"username": email, "password": "wrong-password"}, timeout=15
    )
    assert r.status_code == 401, f"existing-user failure -> {r.status_code}"
    assert h.rate_bucket_hits("login") >= limit, "existing-user failure not recorded"

    r = requests.post(
        h.url("/login"),
        json={"username": "ghostx@example.com", "password": "wrong-password"},
        timeout=15,
    )
    assert r.status_code == 429, f"failed login {limit + 1} should be limited, got {r.status_code}"
    assert int(r.headers.get("Retry-After", 0)) > 0

    # The limit is per-IP: even correct credentials are refused while hot.
    r = requests.post(
        h.url("/login"),
        json={"username": h.smoke_user, "password": h.smoke_password},
        timeout=15,
    )
    assert r.status_code == 429


def rl_upload_limit(h):
    limit, _ = h.rate_limit("upload")
    h.clear_rate_buckets()
    _, _, session = h.new_user()
    # featureB=False keeps the tighter GPU bucket out of this test.
    for i in range(limit):
        r = h.upload(session, image_path=h.stub_result_png, feature_b=False)
        assert r.status_code == 202, f"upload {i + 1}/{limit} -> {r.status_code}"
    r = h.upload(session, image_path=h.stub_result_png, feature_b=False)
    assert r.status_code == 429, f"upload {limit + 1} should be limited, got {r.status_code}"
    assert int(r.headers.get("Retry-After", 0)) > 0


def rl_gpu_upload_limit_for_normal_users(h):
    limit, _ = h.rate_limit("upload_gpu")
    h.clear_rate_buckets()
    _, _, session = h.new_user()
    for i in range(limit):
        r = h.upload(session, image_path=h.stub_result_png, feature_b=True)
        assert r.status_code == 202, f"gpu upload {i + 1}/{limit} -> {r.status_code}"
    r = h.upload(session, image_path=h.stub_result_png, feature_b=True)
    assert r.status_code == 429, f"gpu upload {limit + 1} should be limited, got {r.status_code}"


def rl_smoke_user_bypasses_gpu_limit(h):
    # The configured SMOKE_TEST_USER bypasses the GPU cap so CI can upload
    # repeatedly; the plain upload bucket still applies.
    gpu_limit, _ = h.rate_limit("upload_gpu")
    h.clear_rate_buckets()
    session = h.smoke_session()
    for i in range(gpu_limit + 2):
        r = h.upload(session, image_path=h.stub_result_png, feature_b=True)
        assert r.status_code == 202, f"smoke gpu upload {i + 1} -> {r.status_code} {r.text}"


def rl_resend_limit(h):
    limit, _ = h.rate_limit("resend")
    h.clear_rate_buckets()
    email = _register_only(h, prefix="rlresend")
    for i in range(limit):
        r = requests.post(h.url("/resend-confirmation"), json={"username": email}, timeout=15)
        assert r.status_code == 200, f"resend {i + 1}/{limit} -> {r.status_code}"
    r = requests.post(h.url("/resend-confirmation"), json={"username": email}, timeout=15)
    assert r.status_code == 429, f"resend {limit + 1} should be limited, got {r.status_code}"


def rl_tier_limit_configured_but_not_enforced(h):
    # KNOWN GAP: .config.json defines a 'tier' limit but
    # update_subscription_tier() never calls the rate limiter. This test
    # documents current behavior; it will fail (correctly) once enforced.
    limit, _ = h.rate_limit("tier")
    h.clear_rate_buckets()
    email, _, _ = h.new_user()
    for i in range(limit + 1):
        r = requests.patch(
            h.url(f"/user/{email}/tier"),
            headers={"X-Admin-Key": h.admin_key},
            json={"tier_id": 1},
            timeout=15,
        )
        assert r.status_code == 200, \
            f"tier change {i + 1} -> {r.status_code} (limit now enforced? update this test)"


# ===========================================================================
# Tier Management
# ===========================================================================

def tier_change_requires_admin_key(h):
    email, _, _ = h.new_user()
    r = requests.patch(h.url(f"/user/{email}/tier"), json={"tier_id": 2}, timeout=15)
    assert r.status_code == 401, "missing admin key must be rejected"
    r = requests.patch(
        h.url(f"/user/{email}/tier"),
        headers={"X-Admin-Key": "definitely-wrong"},
        json={"tier_id": 2},
        timeout=15,
    )
    assert r.status_code == 401, "wrong admin key must be rejected"
    assert h.get_user(email)["subscription_tier_id"] == 1, "tier changed despite rejection"


def tier_change_with_valid_key(h):
    email, _, _ = h.new_user()
    r = requests.patch(
        h.url(f"/user/{email}/tier"),
        headers={"X-Admin-Key": h.admin_key},
        json={"tier_id": 3},
        timeout=15,
    )
    assert r.status_code == 200, r.text
    assert r.json().get("success") is True
    assert h.get_user(email)["subscription_tier_id"] == 3


def tier_change_rejects_bad_tier_id(h):
    email, _, _ = h.new_user()
    for payload in ({"tier_id": "2"}, {"tier_id": None}, {}):
        r = requests.patch(
            h.url(f"/user/{email}/tier"),
            headers={"X-Admin-Key": h.admin_key},
            json=payload,
            timeout=15,
        )
        assert r.status_code == 400, f"{payload} -> {r.status_code}"
    assert h.get_user(email)["subscription_tier_id"] == 1


def tier_paid_results_are_not_watermarked(h):
    # Free-tier watermarking is asserted in jobs_completes_and_returns_
    # watermarked_png; here the paid path must be byte-identical to the
    # worker output.
    _, _, session = h.new_user(tier=2)
    r = h.upload(session, image_path=h.stub_result_png)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert h.get_job(job_id)["is_free_tier"] == 0, "paid user recorded as free tier"
    res = h.get_result(session, job_id)
    assert res.status_code == 200
    assert hashlib.sha256(res.content).hexdigest() == h.stub_result_sha(), \
        "paid-tier result was modified (watermarked?)"


# ===========================================================================
# Error Handling
# ===========================================================================

def err_non_image_upload_rejected(h):
    _, _, session = h.new_user()
    r = h.upload(session, raw_bytes=b"this is definitely not an image", filename="evil.png")
    assert r.status_code == 400, f"expected 400 for non-image, got {r.status_code}"
    assert "error" in r.json()


def err_upload_missing_file(h):
    session = h.smoke_session()
    r = session.post(h.url("/upload-endpoint"), data={"settings": "{}"}, timeout=15)
    assert r.status_code == 400, f"missing myFile should be 400, got {r.status_code}"


def err_oversized_image_rejected(h):
    _, _, session = h.new_user()
    oversized = os.path.join(h.tmp, "oversized.png")
    make_oversized_png(TEST_IMAGE, oversized)  # 10000x10000 declared in IHDR
    r = h.upload(session, image_path=oversized)
    assert r.status_code == 413, f"expected 413 for >64MP image, got {r.status_code}"
    assert "too large" in r.json()["error"].lower()


def err_malformed_settings_json(h):
    # KNOWN GAP: settings are parsed with an unguarded json.loads() before
    # any validation, so malformed JSON surfaces as a 500 instead of a 400.
    # This test pins current behavior; flip it when the backend validates.
    _, _, session = h.new_user()
    with open(h.stub_result_png, "rb") as f:
        r = session.post(
            h.url("/upload-endpoint"),
            files={"myFile": ("t.png", f, "image/png")},
            data={"settings": "{not valid json"},
            timeout=15,
        )
    assert r.status_code == 500, \
        f"expected current-behavior 500 (known gap), got {r.status_code} — backend may now validate settings; update this test"


def err_webhook_without_signature(h):
    r = requests.post(
        h.url("/webhooks/resend"),
        json={"type": "email.bounced", "email": "x@y.com"},
        timeout=15,
    )
    assert r.status_code == 401, "unsigned webhook must be rejected"


def err_webhook_with_bad_signature(h):
    payload = json.dumps({"type": "email.bounced", "email": "x@y.com"}).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)
    headers["svix-signature"] = "v1,aW52YWxpZC1zaWduYXR1cmU="  # garbage
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 401


def err_webhook_valid_bounce_suppresses(h):
    email = f"bounce-{random_string(8)}@example.com"
    # Real Resend shape: recipient nested under data.to (array), bounce
    # details under data.bounce. The old handler read a top-level 'email'
    # field that Resend never sends — tests must use the real contract or
    # they pin the bug instead of the behavior.
    payload = json.dumps({
        "type": "email.bounced",
        "created_at": "2026-12-07T00:00:00.000Z",
        "data": {
            "email_id": "stub-email-id",
            "to": [email],
            "bounce": {"type": "Permanent", "subType": "General",
                       "message": "recipient address unreachable"},
        },
    }).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 200, r.text
    assert h.is_suppressed(email), "bounced address not suppressed"


def err_webhook_complained_suppresses(h):
    email = f"complaint-{random_string(8)}@example.com"
    payload = json.dumps({
        "type": "email.complained",
        "created_at": "2026-12-07T00:00:00.000Z",
        "data": {"email_id": "stub-email-id", "to": [email]},
    }).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 200, r.text
    assert h.is_suppressed(email), "complained address not suppressed"


def err_webhook_missing_recipients_is_noop(h):
    # A validly signed event without data.to must not suppress anything —
    # in particular not the empty string (the pre-fix handler's behavior).
    payload = json.dumps({
        "type": "email.bounced",
        "created_at": "2026-12-07T00:00:00.000Z",
        "data": {"email_id": "stub-email-id"},
    }).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 200, r.text
    assert not h.is_suppressed(""), "empty-string suppression row created"


def err_webhook_nonascii_signature_rejected(h):
    # A non-ASCII svix-signature value used to raise TypeError inside
    # compare_digest and escape as an unauthenticated 500.
    payload = json.dumps({
        "type": "email.bounced",
        "created_at": "2026-12-07T00:00:00.000Z",
        "data": {"to": ["x@y.com"]},
    }).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)
    headers["svix-signature"] = "v1,ünïcöde-sigñature"
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 401, f"non-ASCII signature must 401, not 5xx: {r.status_code}"


def err_webhook_suppression_failure_returns_5xx(h):
    # Regression: a 200 on suppression failure tells Resend the event was
    # handled, so bounces are silently dropped exactly when the DB is
    # contended. Hold a write lock so suppress_email's INSERT hits
    # SQLITE_BUSY (server sqlite3 timeout: 5s), then expect a retryable 5xx.
    email = f"locked-{random_string(8)}@example.com"
    payload = json.dumps({
        "type": "email.bounced",
        "created_at": "2026-12-07T00:00:00.000Z",
        "data": {"email_id": "stub-email-id", "to": [email]},
    }).encode()
    headers, payload = sign_webhook_payload(h.webhook_secret, payload)

    blocker = sqlite3.connect(h.db_path, timeout=1, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")  # take the write lock (WAL-safe)
    try:
        r = requests.post(
            h.url("/webhooks/resend"), headers=headers, data=payload, timeout=30
        )
        assert r.status_code >= 500, f"suppression failure must 5xx for retry, got {r.status_code}"
        assert not h.is_suppressed(email), "address suppressed despite failed INSERT"
    finally:
        blocker.rollback()
        blocker.close()


def err_webhook_stale_timestamp_rejected(h):
    email = f"stalewh-{random_string(8)}@example.com"
    payload = json.dumps({"type": "email.bounced", "email": email}).encode()
    # 400s old: beyond the 300s replay tolerance.
    headers, payload = sign_webhook_payload(h.webhook_secret, payload, timestamp=int(time.time()) - 400)
    r = requests.post(h.url("/webhooks/resend"), headers=headers, data=payload, timeout=15)
    assert r.status_code == 401
    assert not h.is_suppressed(email), "stale webhook must not mutate state"


# ===========================================================================
# Auth Middleware
# ===========================================================================

def mw_protected_route_without_cookie(h):
    r = requests.post(h.url("/tour-complete"), timeout=15)
    assert r.status_code == 401
    assert r.json() == {"success": False}


def mw_protected_route_with_garbage_token(h):
    r = requests.post(
        h.url("/tour-complete"), headers={"Cookie": "session=garbage-token-value"}, timeout=15
    )
    assert r.status_code == 401


def mw_protected_route_with_expired_token(h):
    email, _, _ = h.new_user()
    # Backdated past the 7-day session max_age.
    tok = h.session_token(email, age_seconds=8 * 86400)
    r = requests.post(h.url("/tour-complete"), headers={"Cookie": f"session={tok}"}, timeout=15)
    assert r.status_code == 401


def mw_protected_route_with_valid_token(h):
    email, _, _ = h.new_user()
    tok = h.session_token(email)
    r = requests.post(h.url("/tour-complete"), headers={"Cookie": f"session={tok}"}, timeout=15)
    assert r.status_code == 200
    assert r.json().get("success") is True
    assert h.get_user(email)["has_completed_tour"] == 1, "tour completion not persisted"


def mw_anonymous_upload_is_ip_bound(h):
    # Uploads are deliberately open to anonymous callers: the job is bound
    # to the caller IP and treated as free tier. Documents current design.
    r = h.upload(image_path=h.stub_result_png, feature_b=True)  # no session
    assert r.status_code == 202, r.text
    row = h.get_job(r.json()["job_id"])
    assert row["owner"].startswith("ip:"), f"anonymous job owner is {row['owner']!r}"
    assert row["is_free_tier"] == 1


# ===========================================================================
# Runner
# ===========================================================================

CATEGORIES = [
    ("Authentication", [
        ("register creates inactive user and queues confirmation email", auth_register_creates_user),
        ("register normalizes case and never leaks account existence", auth_register_normalizes_and_responds_identically),
        ("register validates email and password", auth_register_validation),
        ("login blocked before email confirmation", auth_login_blocked_before_confirmation),
        ("confirmation token activates the account", auth_confirm_activates_account),
        ("second confirmation reports already confirmed", auth_confirm_twice_says_already_confirmed),
        ("garbage confirmation token renders friendly page", auth_confirm_garbage_token),
        ("expired confirmation token rejected", auth_confirm_expired_token),
        ("login sets httponly session cookie", auth_login_sets_session_cookie),
        ("login with wrong password returns 401", auth_login_wrong_password),
        ("login does not leak account existence", auth_login_no_existence_leak),
        ("login with malformed stored hash returns 401, not 500", auth_login_malformed_hash_rejected),
        ("login validates email format", auth_login_invalid_email_format),
        ("resend-confirmation queues another email", auth_resend_confirmation),
        ("resend-confirmation does not enumerate accounts", auth_resend_does_not_enumerate),
        ("logout clears the session cookie", auth_logout_clears_cookie),
        ("suppressed email gets 201 but no confirmation email", auth_suppressed_email_gets_no_confirmation),
        ("password reset flow", auth_password_reset),
    ]),
    ("Job Management", [
        ("upload dispatches async job (202) with cold-start estimate", jobs_upload_creates_async_job),
        ("status polling reports pending with phase", jobs_poll_reports_pending_with_phase),
        ("job completes; free-tier result is a watermarked PNG", jobs_completes_and_returns_watermarked_png),
        ("result before completion returns 409", jobs_result_before_ready_returns_409),
        ("result during transient worker failure returns 503 + Retry-After", jobs_result_transient_failure_returns_503),
        ("result on failed job returns 500 with error", jobs_result_failed_job_returns_500),
        ("result on expired output returns 500", jobs_result_expired_output_returns_500),
        ("result on worker timeout returns 500", jobs_result_worker_timeout_returns_500),
        ("job owner isolation: other users and anon get 404", jobs_owner_isolation),
        ("unknown job id returns 404", jobs_unknown_id_returns_404),
        ("stale transient job exceeds max age and expires as error", jobs_stale_transient_job_expires),
        ("failed job status includes stored error", jobs_failed_status_includes_error),
    ]),
    ("Rate Limiting", [
        ("register limit: 4th registration in window is 429", rl_register_limit),
        ("login limit counts only failures, per-IP", rl_login_limit_counts_only_failures),
        ("upload limit: 21st upload in window is 429", rl_upload_limit),
        ("GPU upload limit applies to normal users", rl_gpu_upload_limit_for_normal_users),
        ("smoke-test user bypasses GPU upload limit", rl_smoke_user_bypasses_gpu_limit),
        ("resend limit: 3rd resend in window is 429", rl_resend_limit),
        ("tier limit configured but NOT enforced (known gap)", rl_tier_limit_configured_but_not_enforced),
    ]),
    ("Tier Management", [
        ("tier change requires correct admin key", tier_change_requires_admin_key),
        ("tier change with valid key updates the user", tier_change_with_valid_key),
        ("tier change rejects non-integer tier_id", tier_change_rejects_bad_tier_id),
        ("paid-tier results are not watermarked", tier_paid_results_are_not_watermarked),
    ]),
    ("Error Handling", [
        ("non-image upload rejected with 400", err_non_image_upload_rejected),
        ("upload without file returns 400", err_upload_missing_file),
        ("oversized image (>64MP) rejected with 413", err_oversized_image_rejected),
        ("malformed settings JSON returns 500 (known gap, should be 400)", err_malformed_settings_json),
        ("webhook without signature rejected", err_webhook_without_signature),
        ("webhook with bad signature rejected", err_webhook_with_bad_signature),
        ("valid bounce webhook (real Resend shape) suppresses address", err_webhook_valid_bounce_suppresses),
        ("complaint webhook suppresses address", err_webhook_complained_suppresses),
        ("webhook without recipients suppresses nothing (no empty-string row)", err_webhook_missing_recipients_is_noop),
        ("webhook with non-ASCII signature rejected, not 500", err_webhook_nonascii_signature_rejected),
        ("webhook suppression failure returns 5xx so Resend retries", err_webhook_suppression_failure_returns_5xx),
        ("webhook with stale timestamp rejected", err_webhook_stale_timestamp_rejected),
    ]),
    ("Auth Middleware", [
        ("protected route without cookie returns 401", mw_protected_route_without_cookie),
        ("protected route with garbage token returns 401", mw_protected_route_with_garbage_token),
        ("protected route with expired token returns 401", mw_protected_route_with_expired_token),
        ("protected route with valid token succeeds and persists", mw_protected_route_with_valid_token),
        ("anonymous upload allowed and bound to caller IP", mw_anonymous_upload_is_ip_bound),
    ]),
]


class Runner:
    def __init__(self, harness):
        self.h = harness
        self.passed = 0
        self.failed = 0
        self.skipped = 0
        self.failures = []

    def run_category(self, name, tests):
        bar = "─" * max(4, 62 - len(name))
        print(f"\n── {name} {bar}")
        for test_name, fn in tests:
            try:
                # Clean slate per test; rate-limit tests manage their own
                # buckets explicitly and clear again at their start.
                self.h.clear_rate_buckets()
                fn(self.h)
                self.passed += 1
                print(f"  ✅ {test_name}")
            except Skip as s:
                self.skipped += 1
                print(f"  ⏭️  {test_name} — skipped: {s}")
            except AssertionError as e:
                self.failed += 1
                self.failures.append((name, test_name, str(e)))
                print(f"  ❌ {test_name}\n       {e}")
            except Exception as e:
                self.failed += 1
                self.failures.append((name, test_name, f"{type(e).__name__}: {e}"))
                print(f"  ❌ {test_name}\n       unexpected {type(e).__name__}: {e}")


def main():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    print("🧪 MemoryIllumination smoke test suite (issue #34)")

    h = Harness(repo_root)
    print("   Bootstrapping isolated environment (stubbed modal/resend, fresh DB)…")
    h.start()
    print(f"   API:  {h.base_url}")
    print(f"   DB:   {h.db_path}")
    print(f"   Env:  {h.tmp}")

    runner = Runner(h)
    try:
        for cat_name, tests in CATEGORIES:
            runner.run_category(cat_name, tests)
    finally:
        h.stop()

    print("\n" + "═" * 66)
    total = runner.passed + runner.failed + runner.skipped
    print(f"   {runner.passed}/{total} passed"
          + (f", {runner.failed} FAILED" if runner.failed else "")
          + (f", {runner.skipped} skipped" if runner.skipped else ""))
    if runner.failures:
        print("\n   Failures:")
        for cat, name, err in runner.failures:
            print(f"   [{cat}] {name}\n       {err}")
        print(f"\n   Server log tail:\n{h.server_log_tail(15)}")
        sys.exit(1)
    print("🎉 All smoke tests passed")
    sys.exit(0)


if __name__ == "__main__":
    main()