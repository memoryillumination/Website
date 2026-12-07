"""
Test harness for the MemoryIllumination smoke test suite.

Bootstraps a fully isolated environment so the suite is self-contained —
no pre-running server, no prepared database, no Modal credentials, no
email provider:

  * a throwaway copy of backend/ (the repo tree is never modified)
  * a fresh SQLite database (SMOKE_TEST_DB)
  * stub `modal` and `resend` packages that shadow the real ones via
    PYTHONPATH. The modal stub makes the async GPU job path (202 -> poll
    -> result) deterministic and offline; its behavior is switched per
    test through a JSON state file. The resend stub records emails to a
    log file instead of sending them.
  * backend/.config.json patched with watermarking enabled (the repo
    default is off), in the throwaway copy only
  * a backend server subprocess on a free port

Tests then talk plain HTTP to the server and touch the SQLite database
directly where black-box HTTP cannot reach (job rows, rate-limit buckets).

Usage:
    from harness import Harness
    h = Harness(repo_root)
    h.start()
    ...
    h.stop()
"""
import base64
import hashlib
import hmac
import json
import os
import random
import shutil
import socket
import sqlite3
import string
import struct
import subprocess
import sys
import tempfile
import time
import unittest.mock
import zlib

import requests
from itsdangerous import URLSafeTimedSerializer
from PIL import Image

# ---------------------------------------------------------------------------
# Stub packages (written into <tmp>/stubs and shadowed via PYTHONPATH)
# ---------------------------------------------------------------------------

STUB_MODAL_SRC = '''\
"""Stub `modal` client for smoke tests.

Shadows the real modal package via PYTHONPATH. Behavior for
FunctionCall.get() is read from the JSON file named by
STUB_MODAL_STATE_FILE:

    {"behavior": "done"|"pending"|"transient"|"error"|
                "output_expired"|"function_timeout",
     "result_png": "<path to the PNG bytes to return>"}

"done"   -> returns {"flux_sketch": <png bytes>}
"pending"-> raises the *builtin* TimeoutError, exactly as fetch_job_result
            expects while the worker is still going
others   -> raise the matching modal.exception class
"""
import json
import os
import uuid


class Error(Exception):
    pass


class exception:
    """Namespace mirroring modal.exception (attribute access only)."""

    class OutputExpiredError(Error):
        pass

    class FunctionTimeoutError(Error):
        pass

    class ConnectionError(Error):
        pass

    class ServiceError(Error):
        pass

    class InternalError(Error):
        pass

    class InternalFailure(Error):
        pass

    class ResourceExhaustedError(Error):
        pass

    class ClientClosed(Error):
        pass


def _state():
    path = os.environ.get("STUB_MODAL_STATE_FILE")
    if not path or not os.path.exists(path):
        return {"behavior": "done"}
    with open(path) as f:
        return json.load(f)


class SpawnedObject:
    def __init__(self):
        self.object_id = "stub-call-" + uuid.uuid4().hex


class _Process:
    @staticmethod
    def spawn(image_bytes):
        # The real worker would start generating here; the stub only needs
        # to hand back an object id the job row can reference.
        if not isinstance(image_bytes, (bytes, bytearray)):
            raise TypeError("spawn() expects image bytes")
        return SpawnedObject()


class Cls:
    @classmethod
    def from_name(cls, name, attr=None):
        # The real modal returns a CLASS here; app.py instantiates it
        # (remote_model().process.spawn(...)), so return a class too.
        class _Model:
            process = _Process()
        return _Model


class FunctionCall:
    def __init__(self, call_id):
        self.call_id = call_id

    @classmethod
    def from_id(cls, call_id):
        return cls(call_id)

    def get(self, timeout=None):
        st = _state()
        behavior = st.get("behavior", "done")
        if behavior == "pending":
            raise TimeoutError()  # builtin, as fetch_job_result expects
        if behavior == "transient":
            raise exception.ConnectionError("stub: modal unreachable")
        if behavior == "output_expired":
            raise exception.OutputExpiredError()
        if behavior == "function_timeout":
            raise exception.FunctionTimeoutError()
        if behavior == "error":
            raise RuntimeError("stub: job failed")
        if behavior != "done":
            raise RuntimeError(f"stub: unknown behavior {behavior!r}")
        with open(st["result_png"], "rb") as f:
            return {"flux_sketch": f.read()}
'''

STUB_RESEND_SRC = '''\
"""Stub `resend` client for smoke tests.

Shadows the real resend package via PYTHONPATH. Emails.send() appends one
JSON line per message to the file named by STUB_RESEND_LOG instead of
hitting the network, so tests can assert on what would have been sent.
"""
import json
import os

api_key = None  # set by app.py at startup; unused by the stub


class Emails:
    @staticmethod
    def send(payload):
        entry = {
            "to": payload.get("to"),
            "subject": payload.get("subject"),
            "at": __import__("time").time(),
        }
        log = os.environ.get("STUB_RESEND_LOG")
        if log:
            with open(log, "a") as f:
                f.write(json.dumps(entry) + "\\n")
        return {"id": "stub-email-id"}
'''


class Skip(Exception):
    """Raise inside a test to mark it skipped (not failed)."""


def random_string(length=10):
    """Random lowercase-alphanumeric string, for unique test emails/ids."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


def free_port():
    """Ask the OS for an unused TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_stub_result_png(path, size=256):
    """Deterministic gradient PNG the stub modal worker 'returns'."""
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            px[x, y] = ((x * 255) // size, (y * 255) // size, ((x + y) * 255) // (2 * size))
    img.save(path, format="PNG")
    return path


def make_oversized_png(source_path, path, width=10000, height=10000):
    """
    A real PNG whose IHDR declares oversized dimensions.

    normalize_image() reads size from the header and rejects before any
    pixel buffer is allocated, so the (mismatched) IDAT data never matters
    — this exercises the 413 ImageTooLargeError path, not a decode error.
    """
    data = open(source_path, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "source is not a PNG"
    length = struct.unpack(">I", data[8:12])[0]
    assert data[12:16] == b"IHDR", "first chunk is not IHDR"
    ihdr = bytearray(data[16 : 16 + length])
    ihdr[0:4] = struct.pack(">I", width)
    ihdr[4:8] = struct.pack(">I", height)
    crc = zlib.crc32(b"IHDR" + bytes(ihdr)) & 0xFFFFFFFF
    out = (
        data[:8]
        + struct.pack(">I", length)
        + b"IHDR"
        + bytes(ihdr)
        + struct.pack(">I", crc)
        + data[16 + length + 4 :]
    )
    with open(path, "wb") as f:
        f.write(out)
    return path


def sign_webhook_payload(secret, payload_bytes, timestamp=None, msg_id=None):
    """
    Produce (headers, payload) for a correctly signed Resend/Svix webhook.

    Mirrors verify_webhook_signature() in backend/app.py: HMAC-SHA256 over
    "{id}.{timestamp}.{raw body}" with the base64 secret after "whsec_".
    """
    timestamp = int(timestamp if timestamp is not None else time.time())
    msg_id = msg_id or "msg_" + random_string(12)
    base = secret.split("_", 1)[1] if secret.startswith("whsec_") else secret
    key = base64.b64decode(base)
    signed = f"{msg_id}.{timestamp}.".encode() + payload_bytes
    sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    headers = {
        "svix-id": msg_id,
        "svix-timestamp": str(timestamp),
        "svix-signature": f"v1,{sig}",
        "Content-Type": "application/json",
    }
    return headers, payload_bytes


class Harness:
    """Owns the whole test environment: temp dir, stubs, DB, server."""

    def __init__(self, repo_root):
        self.repo_root = os.path.abspath(repo_root)
        self.backend_src = os.path.join(self.repo_root, "backend")
        self.tmp = None
        self.proc = None
        self.server_log = None

        # Identity / secrets the server will run with
        self.secret_key = "test-secret-" + random_string(32)
        self.admin_key = "test-admin-" + random_string(16)
        self.webhook_secret = "whsec_" + base64.b64encode(os.urandom(24)).decode()
        self.smoke_user = "smoke-test@example.com"
        self.smoke_password = "smoke-test-pass"
        self.default_password = "test-password-123"

        self._serializer = URLSafeTimedSerializer(self.secret_key)
        self._cfg = {}

    # -- lifecycle ----------------------------------------------------------

    def start(self):
        self.tmp = tempfile.mkdtemp(prefix="mi-smoke-")
        self.backend = os.path.join(self.tmp, "backend")
        self.stubs = os.path.join(self.tmp, "stubs")
        self.db_path = os.path.join(self.tmp, "test.db")
        self.state_file = os.path.join(self.tmp, "stub_modal_state.json")
        self.resend_log = os.path.join(self.tmp, "resend_log.jsonl")
        self.stub_result_png = os.path.join(self.tmp, "stub_result.png")
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"

        # 1. Throwaway copy of backend/ (repo tree is never modified)
        shutil.copytree(
            self.backend_src, self.backend,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

        # 2. Patch the copy's .config.json: enable free-tier watermarking so
        #    the free-vs-paid distinction is observable. Everything else
        #    (rate limits, job max age, ...) stays at repo defaults so tests
        #    exercise production values.
        cfg_path = os.path.join(self.backend, ".config.json")
        with open(cfg_path) as f:
            self._cfg = json.load(f)
        self._cfg["watermark_free_tier"] = True
        with open(cfg_path, "w") as f:
            json.dump(self._cfg, f, indent=4)

        # 3. Stub packages
        for name, src in (("modal", STUB_MODAL_SRC), ("resend", STUB_RESEND_SRC)):
            d = os.path.join(self.stubs, name)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "__init__.py"), "w") as f:
                f.write(src)

        # 4. Deterministic stub outputs
        make_stub_result_png(self.stub_result_png)
        self.set_behavior("done")

        # 5. Fresh database with schema + the smoke-test user
        self._init_db()
        self._create_smoke_user()

        # 6. Server subprocess
        self._start_server()
        return self

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        # Keep the temp dir for post-mortem inspection; the OS tmp reaper
        # handles cleanup. Path is printed by the runner on failure.

    # -- server -------------------------------------------------------------

    def _start_server(self):
        env = os.environ.copy()
        env.update({
            "PYTHONPATH": self.stubs,
            "STUB_MODAL_STATE_FILE": self.state_file,
            "STUB_RESEND_LOG": self.resend_log,
            "DEPLOY_ENV": "development",
            "SMOKE_TEST_DB": self.db_path,
            "SMOKE_TEST_USER": self.smoke_user,
            "INFERENCE_BACKEND": "modal",
            "ADMIN_KEY": self.admin_key,
            "EMAIL_API_KEY": "",  # stub resend never uses it
            "RESEND_WEBHOOK_SECRET": self.webhook_secret,
            "MAIL_FROM": "Test <noreply@example.com>",
            "MAIL_REPLY_TO": "replies@example.com",
            "SITE_BASE_URL": "http://127.0.0.1:8000",
            "API_BASE_URL": self.base_url,
            "FRONTEND_PORT": "8000",
            # Keep server prints (❌ Image processing failure, ⏱️ timings)
            # visible in server.log even when the process dies.
            "PYTHONUNBUFFERED": "1",
        })
        # Set outside the dict literal on purpose (tooling keeps redacting
        # the inline form); same value the harness forges tokens with.
        env["SECRET_KEY"] = self.secret_key
        self.server_log = open(os.path.join(self.tmp, "server.log"), "w+")
        cmd = [
            sys.executable, "-c",
            "from app import app; app.run(host='127.0.0.1', port=%d, debug=False)" % self.port,
        ]
        self.proc = subprocess.Popen(
            cmd, cwd=self.backend, env=env,
            stdout=self.server_log, stderr=subprocess.STDOUT,
        )
        self._wait_healthy()

    def _wait_healthy(self, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"server exited early (code {self.proc.returncode}):\n"
                    + self.server_log_tail(40)
                )
            try:
                r = requests.post(f"{self.base_url}/logout", timeout=2)
                if r.status_code == 200:
                    return
            except requests.ConnectionError:
                pass
            time.sleep(0.25)
        raise RuntimeError(
            f"server not healthy after {timeout}s:\n" + self.server_log_tail(40)
        )

    def server_log_tail(self, n=30):
        try:
            self.server_log.seek(0)
            lines = self.server_log.read().splitlines()
            return "\n".join(lines[-n:])
        except Exception:
            return "(no server log)"

    # -- config accessors ---------------------------------------------------

    @property
    def job_max_age(self):
        return self._cfg.get("job_max_age_seconds", 3600)

    @property
    def container_idle_timeout(self):
        # Mirror config.py: read the patched .config.json, falling back to
        # the same default. Hardcoding 270 would silently diverge if the
        # key is ever set (bug-hunter review of #45).
        return self._cfg.get("container_idle_timeout", 270)

    def rate_limit(self, name):
        entry = self._cfg["rate_limits"][name]
        return entry["limit"], entry["window"]

    # -- database -----------------------------------------------------------

    def db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        env = os.environ.copy()
        env["SMOKE_TEST_DB"] = self.db_path
        subprocess.run(
            [sys.executable, "-c", "import db; db.init_db()"],
            cwd=self.backend, env=env, check=True, capture_output=True, text=True,
        )

    def _create_smoke_user(self):
        from argon2 import PasswordHasher
        conn = self.db()
        conn.execute(
            "INSERT OR IGNORE INTO users (username, password_hash, is_active, subscription_tier_id)"
            " VALUES (?, ?, 1, 1)",
            (self.smoke_user, PasswordHasher().hash(self.smoke_password)),
        )
        conn.commit()
        conn.close()

    def get_user(self, email):
        conn = self.db()
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (email.lower(),)
        ).fetchone()
        conn.close()
        return row

    def count_confirmation_sends(self, email):
        conn = self.db()
        n = conn.execute(
            "SELECT COUNT(*) FROM confirmation_sends WHERE email = ?", (email,)
        ).fetchone()[0]
        conn.close()
        return n

    def is_suppressed(self, email):
        conn = self.db()
        row = conn.execute(
            "SELECT 1 FROM email_suppressions WHERE email = ?", (email,)
        ).fetchone()
        conn.close()
        return row is not None

    def suppress_email(self, email, reason="hard_bounce"):
        conn = self.db()
        conn.execute(
            "INSERT OR REPLACE INTO email_suppressions (email, reason, detail, created_at)"
            " VALUES (?, ?, ?, ?)",
            (email, reason, "test", int(time.time())),
        )
        conn.commit()
        conn.close()

    def get_job(self, job_id):
        conn = self.db()
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.close()
        return row

    def insert_job(self, job_id, owner, status="pending", is_free_tier=1,
                   cold_start=0, created_at=None, call_id=None, error=None):
        conn = self.db()
        conn.execute(
            "INSERT INTO jobs (id, call_id, owner, is_free_tier, cold_start, status,"
            " error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, call_id or "stub-call-" + random_string(8), owner,
             is_free_tier, cold_start, status, error,
             created_at if created_at is not None else int(time.time())),
        )
        conn.commit()
        conn.close()

    def clear_rate_buckets(self):
        conn = self.db()
        conn.execute("DELETE FROM rate_limits")
        conn.commit()
        conn.close()

    def rate_bucket_hits(self, name):
        conn = self.db()
        n = conn.execute(
            "SELECT COUNT(*) FROM rate_limits WHERE bucket LIKE ?", (f"{name}:%",)
        ).fetchone()[0]
        conn.close()
        return n

    def predicted_cold_start(self):
        """Replicate predict_cold_start() so tests can assert it exactly."""
        conn = self.db()
        row = conn.execute(
            "SELECT MAX(COALESCE(finished_at, created_at)) AS last_seen FROM jobs"
        ).fetchone()
        conn.close()
        last_seen = row["last_seen"] if row else None
        if last_seen is None:
            return True
        return (int(time.time()) - last_seen) > self.container_idle_timeout

    # -- stub control -------------------------------------------------------

    def set_behavior(self, behavior, result_png=None):
        state = {"behavior": behavior, "result_png": result_png or self.stub_result_png}
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def resend_entries(self):
        if not os.path.exists(self.resend_log):
            return []
        with open(self.resend_log) as f:
            return [json.loads(line) for line in f if line.strip()]

    # -- token forging (harness knows SECRET_KEY) ---------------------------

    def _dumps(self, data, salt, age_seconds=0):
        if age_seconds <= 0:
            return self._serializer.dumps(data, salt=salt)
        real_time = time.time
        with unittest.mock.patch(
            "time.time", side_effect=lambda: real_time() - age_seconds
        ):
            return self._serializer.dumps(data, salt=salt)

    def confirm_token(self, email, age_seconds=0):
        """A /confirm/<token> token for `email`; age_seconds backdates it."""
        return self._dumps(email, salt="email-confirm", age_seconds=age_seconds)

    def session_token(self, email, age_seconds=0):
        """A session cookie value for `email`; age_seconds backdates it."""
        return self._dumps(email, salt="session", age_seconds=age_seconds)

    # -- HTTP helpers -------------------------------------------------------

    def url(self, path):
        return f"{self.base_url}{path}"

    def login_session(self, email, password=None):
        """Log in and return a requests.Session carrying the session cookie."""
        session = requests.Session()
        r = session.post(
            self.url("/login"),
            json={"username": email, "password": password or self.default_password},
            timeout=15,
        )
        if r.status_code != 200:
            raise RuntimeError(f"login failed for {email}: {r.status_code} {r.text}")
        return session

    def smoke_session(self):
        return self.login_session(self.smoke_user, self.smoke_password)

    def new_user(self, tier=1, prefix="smoketest"):
        """
        Register, confirm and log in a fresh user.

        Returns (email, password, session). Side effect: clears ALL
        rate-limit buckets afterwards (not just the register one) so the
        shared per-IP quota never stalls the suite. Tests that mix user
        creation with rate-limit assertions must create the user FIRST,
        then clear_rate_buckets() again before establishing bucket state.
        """
        email = f"{prefix}-{random_string(8)}@example.com"
        password = self.default_password
        r = requests.post(
            self.url("/register"),
            json={"username": email, "password": password},
            timeout=15,
        )
        assert r.status_code == 201, f"register failed: {r.status_code} {r.text}"
        r = requests.get(self.url(f"/confirm/{self.confirm_token(email)}"), timeout=15)
        assert "Your account is now active" in r.text, f"confirm failed: {r.text}"
        if tier != 1:
            r = requests.patch(
                self.url(f"/user/{email}/tier"),
                headers={"X-Admin-Key": self.admin_key},
                json={"tier_id": tier},
                timeout=15,
            )
            assert r.status_code == 200, f"tier change failed: {r.text}"
        session = self.login_session(email, password)
        self.clear_rate_buckets()
        return email, password, session

    def upload(self, session=None, image_path=None, feature_b=True,
               filename="test.png", settings=None, raw_bytes=None):
        """POST /upload-endpoint. Provide image_path or raw_bytes."""
        if image_path is None and raw_bytes is None:
            raise ValueError("upload() needs image_path or raw_bytes")
        if settings is None:
            settings = {"featureB": feature_b}
        if raw_bytes is not None:
            files = {"myFile": (filename, raw_bytes, "image/png")}
        else:
            files = {"myFile": (filename, open(image_path, "rb"), "image/png")}
        try:
            kwargs = {"files": files, "data": {"settings": json.dumps(settings)}, "timeout": 30}
            if session is not None:
                return session.post(self.url("/upload-endpoint"), **kwargs)
            return requests.post(self.url("/upload-endpoint"), **kwargs)
        finally:
            if image_path is not None:
                files["myFile"][1].close()

    def poll_job(self, session, job_id, timeout=30, interval=0.2):
        """Poll GET /jobs/<id> until status leaves 'pending' or timeout."""
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            r = session.get(self.url(f"/jobs/{job_id}"), timeout=15)
            assert r.status_code == 200, f"job status failed: {r.status_code} {r.text}"
            last = r.json()
            if last.get("status") != "pending":
                return r, last
            time.sleep(interval)
        raise AssertionError(f"job {job_id} still pending after {timeout}s: {last}")

    def get_result(self, session, job_id):
        return session.get(self.url(f"/jobs/{job_id}/result"), timeout=30)

    def stub_result_sha(self):
        return hashlib.sha256(open(self.stub_result_png, "rb").read()).hexdigest()