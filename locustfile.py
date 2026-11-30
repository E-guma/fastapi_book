"""Locust load test for the chpt_8 FastAPI creature/explorer API.

HOW TO RUN (from the repository root, Windows/PowerShell)
---------------------------------------------------------
1. Install once:           uv add --dev locust
2. Start the API in another terminal, from chpt_8/src, WITHOUT --reload:

       cd chpt_8\\src
       $env:CRYPTID_SQLITE_DB = "C:\\temp\\loadtest.db"   # throwaway DB (recommended)
       uv run uvicorn main:app

   (SQLite has no WAL mode here, so writes serialize. Use a throwaway DB so the
   seeded/patched rows don't pollute your real data.)
3. Provide credentials (never hardcoded; never printed):

       $env:LOAD_USERNAME = "loaduser"
       $env:LOAD_PASSWORD = "<password>"

   Fallback order if those env vars are unset: LOAD_USERNAME/LOAD_PASSWORD in
   chpt_8/src/.env, then ADMIN_USERNAME/ADMIN_PASSWORD from the same file.
   Prefer a normal "user" account (create one with POST /user/ using an admin
   token) so the test does not run with admin rights. Without credentials only
   AnonymousUser runs; AuthenticatedUser stops itself.

4. Interactive web UI (http://localhost:8089):

       uv run locust -f locustfile.py --host http://127.0.0.1:8000

5. Headless with an HTML report:

       uv run locust -f locustfile.py --host http://127.0.0.1:8000 `
           --headless -u 50 -r 2 -t 2m --html report.html --csv results

   Keep the spawn rate (-r) low: each AuthenticatedUser logs in once, and
   Argon2 password hashing is intentionally expensive, so a login burst
   measures hashing, not your endpoints.

ASSUMPTIONS
-----------
* Only stdlib + locust + requests are imported (python-dotenv is imported
  lazily for the optional .env fallback). No app modules, so config.py's
  required-env-var validation is never triggered here.
* On test start, a few records are seeded with a plain requests.Session (not
  measured). 409 (already exists) is fine, so restarts are idempotent.
* PATCH only touches dedicated "LoadTest-Patch-Target" rows, never sample data.
* No DELETE route, /user/delete_all or /auth/google/* is ever called.
* The JWT lasts 30 minutes; on a 401 the user logs in again.
"""

from __future__ import annotations

import logging
import os
import random
import uuid
from pathlib import Path
from urllib.parse import quote

import requests
from locust import HttpUser, between, events, task
from locust.exception import StopUser

log = logging.getLogger("locustfile")

DEFAULT_HOST = os.getenv("LOCUST_HOST", "http://127.0.0.1:8000")
ENV_RELATIVE = Path("chpt_8") / "src" / ".env"


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------
def _find_env_file() -> Path | None:
    """Look for chpt_8/src/.env from the cwd and from this file's parents."""
    candidates = [Path.cwd() / ENV_RELATIVE]
    candidates += [p / ENV_RELATIVE for p in Path(__file__).resolve().parents]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _load_credentials() -> tuple[str, str] | None:
    username = os.getenv("LOAD_USERNAME")
    password = os.getenv("LOAD_PASSWORD")
    if username and password:
        return username, password

    env_file = _find_env_file()
    if env_file is None:
        return None
    try:
        from dotenv import dotenv_values
    except ImportError:
        log.warning("python-dotenv not installed; skipping .env credential fallback")
        return None

    values = dotenv_values(env_file)
    for ukey, pkey in (
        ("LOAD_USERNAME", "LOAD_PASSWORD"),
        ("ADMIN_USERNAME", "ADMIN_PASSWORD"),
    ):
        if values.get(ukey) and values.get(pkey):
            return values[ukey], values[pkey]  # type: ignore[return-value]
    return None


CREDENTIALS = _load_credentials()


# --------------------------------------------------------------------------
# Seed data (shapes match model/creature.py and model/explorer.py)
# --------------------------------------------------------------------------
SEED_CREATURES = [
    {"name": "Yeti", "aka": "Abominable Snowman", "country": "CN",
     "area": "Himalayas", "description": "Hirsute Himalayan"},
    {"name": "Bigfoot", "aka": "Sasquatch", "country": "US",
     "area": "*", "description": "Yeti's Cousin Eddie"},
]
PATCH_CREATURE = {"name": "LoadTest-Patch-Target", "aka": "none", "country": "US",
                  "area": "test", "description": "load test row"}

SEED_EXPLORERS = [
    {"name": "Claude Hande", "country": "FR",
     "description": "Scarce during full moons"},
    {"name": "Noah Weiser", "country": "DE", "description": "Myopic machete man"},
]
PATCH_EXPLORER = {"name": "LoadTest-Patch-Target", "country": "US",
                  "description": "load test row"}

CREATURE_NAMES = [c["name"] for c in SEED_CREATURES]
EXPLORER_NAMES = [e["name"] for e in SEED_EXPLORERS]
MISSING_NAME = "NoSuchRecord"  # exercises the 404 path

# Set to True by the test_start listener when seeding succeeded.
SEED_STATE = {"ok": False}


@events.test_start.add_listener
def seed_data(environment, **_kwargs):
    """Seed a few records (unmeasured). 409 means 'already there' and is fine."""
    if not CREDENTIALS:
        log.warning("No credentials found; skipping seeding.")
        return
    host = (environment.host or DEFAULT_HOST).rstrip("/")
    username, password = CREDENTIALS
    try:
        session = requests.Session()
        resp = session.post(
            f"{host}/auth/token",
            data={"username": username, "password": password},
            timeout=30,
        )
        if resp.status_code != 200:
            log.warning("Seeding login failed (HTTP %s); skipping seeding.", resp.status_code)
            return
        session.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"

        all_ok = True
        batches = (
            ("/creature/", SEED_CREATURES + [PATCH_CREATURE]),
            ("/explorer/", SEED_EXPLORERS + [PATCH_EXPLORER]),
        )
        for path, items in batches:
            for item in items:
                r = session.post(f"{host}{path}", json=item, timeout=30)
                if r.status_code not in (200, 201, 409):
                    all_ok = False
                    log.warning("Seeding %s %r -> HTTP %s", path, item["name"], r.status_code)
        SEED_STATE["ok"] = all_ok
    except (requests.RequestException, KeyError, ValueError) as exc:
        log.warning("Seeding failed: %s", exc)


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------
def _check(resp, ok=(200,), expect_list=False) -> None:
    """Mark a catch_response result as success/failure."""
    if resp.status_code not in ok:
        resp.failure(f"HTTP {resp.status_code}: {resp.text[:200]}")
        return
    if expect_list:
        try:
            data = resp.json()
        except ValueError:
            resp.failure("response body is not JSON")
            return
        if not isinstance(data, list):
            resp.failure("expected a JSON array")
            return
    resp.success()


def _health(client) -> None:
    with client.get("/health", name="/health", catch_response=True) as resp:
        _check(resp)


def _get_list(client, path: str) -> None:
    with client.get(path, name=path, catch_response=True) as resp:
        _check(resp, expect_list=True)


def _get_one(client, prefix: str, names: list[str]) -> None:
    """GET /<prefix>/{name}; ~10% of lookups target a missing name (404)."""
    if random.random() < 0.9:
        name = random.choice(names)
        ok = (200,) if SEED_STATE["ok"] else (200, 404)
    else:
        name = MISSING_NAME
        ok = (404,)
    url = f"{prefix}/{quote(name, safe='')}"
    with client.get(url, name=f"{prefix}/[name]", catch_response=True) as resp:
        _check(resp, ok=ok)


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------
class AnonymousUser(HttpUser):
    """Unauthenticated visitor: health check plus public reads."""

    weight = 3
    host = DEFAULT_HOST
    wait_time = between(0.5, 2)

    @task(1)
    def health(self):
        _health(self.client)

    @task(5)
    def list_creatures(self):
        _get_list(self.client, "/creature/")

    @task(4)
    def list_explorers(self):
        _get_list(self.client, "/explorer/")

    @task(3)
    def get_creature(self):
        _get_one(self.client, "/creature", CREATURE_NAMES)

    @task(2)
    def get_explorer(self):
        _get_one(self.client, "/explorer", EXPLORER_NAMES)


class AuthenticatedUser(HttpUser):
    """Logs in once, then mixes /auth/me, public reads and a rare PATCH."""

    weight = 1
    host = DEFAULT_HOST
    wait_time = between(1, 3)

    def on_start(self):
        if not CREDENTIALS:
            log.error("No credentials (LOAD_USERNAME/LOAD_PASSWORD); stopping this user.")
            raise StopUser()
        if not self._login():
            log.error("Login failed; stopping this user.")
            raise StopUser()

    def _login(self) -> bool:
        username, password = CREDENTIALS  # type: ignore[misc]
        with self.client.post(
            "/auth/token",
            data={"username": username, "password": password},  # form-encoded
            name="/auth/token [login]",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"login failed: HTTP {resp.status_code}")
                return False
            try:
                token = resp.json()["access_token"]
            except (ValueError, KeyError):
                resp.failure("login response had no access_token")
                return False
            resp.success()
        self.client.headers["Authorization"] = f"Bearer {token}"
        return True

    def _relogin_or_stop(self) -> None:
        if not self._login():
            raise StopUser()

    @task(5)
    def me(self):
        expired = False
        with self.client.get("/auth/me", name="/auth/me", catch_response=True) as resp:
            if resp.status_code == 401:
                resp.failure("401 (token expired?); logging in again")
                expired = True
            else:
                _check(resp)
        if expired:
            self._relogin_or_stop()

    @task(4)
    def list_creatures(self):
        _get_list(self.client, "/creature/")

    @task(3)
    def list_explorers(self):
        _get_list(self.client, "/explorer/")

    @task(3)
    def get_creature(self):
        _get_one(self.client, "/creature", CREATURE_NAMES)

    @task(2)
    def get_explorer(self):
        _get_one(self.client, "/explorer", EXPLORER_NAMES)

    @task(1)
    def patch_creature(self):
        self._patch("/creature", PATCH_CREATURE)

    @task(1)
    def patch_explorer(self):
        self._patch("/explorer", PATCH_EXPLORER)

    def _patch(self, prefix: str, target: dict) -> None:
        """Update only the dedicated patch-target row, keeping its name."""
        body = dict(target, description=f"load test update {uuid.uuid4().hex[:8]}")
        ok = (200,) if SEED_STATE["ok"] else (200, 404)
        url = f"{prefix}/{quote(target['name'], safe='')}"
        expired = False
        with self.client.patch(
            url, json=body, name=f"{prefix}/[name]", catch_response=True
        ) as resp:
            if resp.status_code == 401:
                resp.failure("401 (token expired?); logging in again")
                expired = True
            else:
                _check(resp, ok=ok)
        if expired:
            self._relogin_or_stop()
