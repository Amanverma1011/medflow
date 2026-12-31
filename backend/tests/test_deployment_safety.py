"""Settings that must stop a start, client addresses, login limits and the shared demo accounts.

Created On 31 December 2026
"""
import asyncio
from datetime import timedelta

import jwt
import pytest
from starlette.requests import Request

from app.core import clock, ratelimit
from app.core.config import Settings, get_settings, settings
from app.core.network import client_ip
from app.security.auth import ALGORITHM
from app.services import bootstrap

DEMO = "demo.medflow.ai"
STRONG = "k" * 48
SAFE = {"app_env": "production", "jwt_secret": STRONG, "analytics_db_password": "another-long-password",
        "cookie_secure": True}


def make(**values) -> Settings:
    return Settings(_env_file=None, **values)


def request(headers: dict[str, str], peer: str = "10.0.0.5") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "client": (peer, 1234)})


# ------------------------------------------------------------------------------- start-up
def test_safe_production_settings_are_accepted():
    make(**SAFE).check()


@pytest.mark.parametrize("change", [
    {"jwt_secret": "change-me-in-production"}, {"jwt_secret": "short"}, {"jwt_secret": ""},
    {"analytics_db_password": "medflow_ro"}, {"cookie_secure": False}, {"auto_seed": True}])
def test_unsafe_settings_stop_the_start(change):
    with pytest.raises(RuntimeError):
        make(**{**SAFE, **change}).check()


def test_an_unknown_environment_name_is_treated_like_production():
    with pytest.raises(RuntimeError):
        make(app_env="prod").check()


def test_a_public_demo_has_to_be_asked_for():
    make(**{**SAFE, "auto_seed": True, "public_demo": True}).check()


def test_the_published_placeholder_never_signs_tokens(monkeypatch):
    for name in ("JWT_SECRET", "APP_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET", "change-me-in-production")
    get_settings.cache_clear()
    first = get_settings().jwt_secret
    get_settings.cache_clear()
    assert first != "change-me-in-production" and len(first) >= 32
    assert get_settings().jwt_secret != first
    get_settings.cache_clear()


def test_a_token_signed_with_the_placeholder_is_refused(client):
    forged = jwt.encode({"sub": "1", "typ": "access", "exp": 4102444800}, "change-me-in-production", ALGORITHM)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


# ------------------------------------------------------------------------------- client address
def test_forwarded_addresses_are_ignored_by_default():
    assert client_ip(request({"X-Forwarded-For": "1.2.3.4"})) == "10.0.0.5"


def test_only_the_part_added_by_our_proxy_is_used(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    assert client_ip(request({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"})) == "203.0.113.9"
    assert client_ip(request({"X-Forwarded-For": "not an address"})) == "10.0.0.5"
    assert client_ip(request({})) == "10.0.0.5"


def test_an_address_header_set_by_the_platform_can_be_used(monkeypatch):
    monkeypatch.setattr(settings, "client_ip_header", "CF-Connecting-IP")
    headers = {"X-Forwarded-For": "6.6.6.6", "CF-Connecting-IP": "203.0.113.9"}
    assert client_ip(request(headers)) == "203.0.113.9"


# ------------------------------------------------------------------------------- login limits
def attempt(client, email, address, password="wrong-password"):
    return client.post("/api/auth/login", json={"email": email, "password": password},
                       headers={"X-Forwarded-For": address}).status_code


def test_changing_the_forwarded_address_does_not_reset_the_limit(client):
    codes = [attempt(client, "nobody@example.org", f"198.51.100.{i}") for i in range(12)]
    assert codes[-1] == 429


def test_guesses_on_one_account_from_many_addresses_are_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    codes = [attempt(client, f"nurse@{DEMO}", f"198.51.100.{i}") for i in range(25)]
    assert codes[0] == 401 and codes[-1] == 429
    assert attempt(client, f"doctor@{DEMO}", "203.0.113.1", settings.demo_password) == 200
    client.cookies.clear()


def test_correct_logins_do_not_use_up_the_account_limit(client, monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    codes = {attempt(client, f"nurse@{DEMO}", f"198.51.100.{i}", settings.demo_password) for i in range(25)}
    assert codes == {200}
    client.cookies.clear()


def test_old_limit_entries_are_removed(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock[0])
    for i in range(ratelimit.SWEEP_EVERY - 1):
        ratelimit.hit(f"test:{i}", 5, 60)
    clock[0] += 3600
    ratelimit.hit("test:last", 5, 60)
    assert len(ratelimit._hits) == 1


# ------------------------------------------------------------------------------- shared demo accounts
def staff_id(client, auth, email):
    found = client.get(f"/api/users?q={email}", headers=auth("superadmin")).json()["items"]
    return next(u["id"] for u in found if u["email"] == email)


def test_visitors_of_a_public_demo_cannot_lock_each_other_out(client, auth, monkeypatch):
    user_id = staff_id(client, auth, f"nurse@{DEMO}")
    monkeypatch.setattr(settings, "public_demo", True)
    r = client.patch(f"/api/users/{user_id}", json={"is_active": False}, headers=auth("superadmin"))
    assert r.status_code == 403
    r = client.post("/api/users", headers=auth("superadmin"), json={
        "email": "new.staff@example.org", "password": "Sup3rSecret", "full_name": "New Staff", "roles": ["nurse"]})
    assert r.status_code == 403


def test_the_hospital_cannot_be_wiped_by_the_demo_button_in_production(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "production")
    assert client.post("/api/demo/load", headers=auth("superadmin")).status_code == 403


def test_demo_logins_are_only_announced_by_a_demo(client, monkeypatch):
    assert client.get("/api/demo").json()["enabled"] is True
    monkeypatch.setattr(settings, "app_env", "production")
    assert client.get("/api/demo").json() == {"enabled": False, "password": None, "registration": True}


def test_a_public_demo_does_not_show_who_visited(client, auth, monkeypatch):
    attempt(client, "real.person@example.org", "198.51.100.7")
    path = "/api/audit-logs?size=100"
    before = client.get(path, headers=auth("superadmin")).json()["items"]
    assert "real.person@example.org" in {e["user"] for e in before} and "hidden" not in {e["ip"] for e in before}
    monkeypatch.setattr(settings, "public_demo", True)
    after = client.get(path, headers=auth("superadmin"))
    assert "real.person" not in after.text and {e["ip"] for e in after.json()["items"]} == {"hidden"}
    assert client.get(f"{path}&q=real.person", headers=auth("superadmin")).json()["total"] == 0


def test_a_public_demo_collects_no_personal_details(client, monkeypatch):
    monkeypatch.setattr(settings, "public_demo", True)
    r = client.post("/api/auth/register", json={
        "email": "visitor@example.org", "password": "Sup3rSecret", "full_name": "A Visitor",
        "date_of_birth": "1990-04-02", "gender": "Female"})
    assert r.status_code == 403
    assert client.get("/api/demo").json()["registration"] is False


def test_an_old_public_demo_is_loaded_again_once(db, monkeypatch):
    loads = []

    async def load(_):
        loads.append(1)

    monkeypatch.setattr(bootstrap, "load_demo", load)
    monkeypatch.setattr(settings, "auto_seed", True)
    tomorrow = clock.now() + timedelta(days=1)
    monkeypatch.setattr(bootstrap, "now", lambda: tomorrow)
    asyncio.run(bootstrap.refresh_public_demo(db))
    assert loads == []  # never without PUBLIC_DEMO
    monkeypatch.setattr(settings, "public_demo", True)
    asyncio.run(bootstrap.refresh_public_demo(db))
    assert loads == [1]
    monkeypatch.setattr(bootstrap, "now", clock.now)
    asyncio.run(bootstrap.refresh_public_demo(db))
    assert loads == [1]
