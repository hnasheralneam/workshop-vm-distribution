"""Limits are per person: a shared address is never a shared allowance."""
import json

import pytest

import server


@pytest.fixture
def portal(tmp_path, monkeypatch):
    (tmp_path / "configs.json").write_text("{}")
    (tmp_path / "pool.json").write_text(json.dumps([]))
    monkeypatch.setattr(server, "CONFIGS_FILE", tmp_path / "configs.json")
    monkeypatch.setattr(server, "POOL_FILE", tmp_path / "pool.json")
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    monkeypatch.setattr(server.limiter, "enabled", True)
    server.limiter.reset()
    yield
    server.limiter.reset()


def _browser(page="/"):
    """A browser that loaded the portal page; all share one IP and User-Agent."""
    client = server.app.test_client()
    client.get(page)
    return client


def _claims(client, count, **kwargs):
    return [client.post("/api/claim", json={"code": "NOPE"}, **kwargs).status_code
            for _ in range(count)]


@pytest.mark.parametrize("page", ["/", "/claim", "/claim/x"])
def test_identical_laptops_have_separate_limits(portal, page):
    first, second = _browser(page), _browser(page)
    assert _claims(first, 16) == [404] * 15 + [429]
    assert _claims(second, 1) == [404]


def test_user_agent_separates_browsers_without_cookies(portal):
    client = server.app.test_client()
    assert _claims(client, 16, headers={"User-Agent": "A"})[-1] == 429
    assert _claims(client, 1, headers={"User-Agent": "B"}) == [404]


def test_a_network_has_no_cap_of_its_own(portal):
    assert _claims(_browser(), 200)[-1] == 429
    assert {_claims(_browser(), 1)[0] for _ in range(150)} == {404}


def test_admin_limit_is_per_address_not_per_browser(portal):
    """Admin routes key on the client address alone: a second browser behind
    the same address shares the bucket (the old per-browser key let each
    cookie/UA mint a fresh one)."""
    first, second = _browser(), _browser()
    codes = [first.get("/api/admin/pools").status_code for _ in range(61)]
    assert codes[-1] == 429 and codes[-2] != 429
    assert second.get("/api/admin/pools").status_code == 429


def test_admin_limit_survives_user_agent_rotation(portal, monkeypatch):
    """Rotating the User-Agent used to give every request a fresh bucket
    (70 rotating-UA requests -> 70x401, zero 429: unthrottled brute-force).
    Keyed on the address, the cap fires regardless of headers."""
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    client = server.app.test_client()
    codes = [client.get("/api/admin/pools",
                        headers={"User-Agent": f"rot-{i}/1.0"}).status_code
             for i in range(70)]
    assert codes[:60] == [401] * 60
    assert set(codes[60:]) == {429}


def test_join_page_identifies_its_visitor(portal):
    first, second = _browser("/r/u1"), _browser("/r/u1")
    codes = [first.post("/api/open/u1").status_code for _ in range(31)]
    assert codes == [404] * 30 + [429]
    assert second.post("/api/open/u1").status_code == 404


def test_cookie_is_kept_once_set(portal):
    client = _browser()
    assert "Set-Cookie" not in client.get("/").headers


def test_trusted_caller_can_release_without_a_limit(portal):
    client = server.app.test_client()
    codes = {client.post("/api/release", json={"uid": "x"},
                         headers={"X-Portal-Secret": "sec"}).status_code
             for _ in range(70)}
    assert codes == {404}
