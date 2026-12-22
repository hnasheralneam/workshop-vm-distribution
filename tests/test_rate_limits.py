"""Limits are per browser, with a looser cap per network."""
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


def test_one_blocked_browser_does_not_use_up_the_network_cap(portal):
    assert _claims(_browser(), 200)[-1] == 429
    assert _claims(_browser(), 1) == [404]


def test_a_class_of_thirty_can_claim_at_once(portal):
    assert {_claims(_browser(), 1)[0] for _ in range(30)} == {404}


def test_new_identities_cannot_escape_the_network_cap(portal):
    codes = [_claims(_browser(), 1)[0] for _ in range(61)]
    assert codes == [404] * 60 + [429]


def test_cookie_is_kept_once_set(portal):
    client = _browser()
    assert "Set-Cookie" not in client.get("/").headers


def test_trusted_caller_can_release_without_a_limit(portal):
    client = server.app.test_client()
    codes = {client.post("/api/release", json={"uid": "x"},
                         headers={"X-Portal-Secret": "sec"}).status_code
             for _ in range(70)}
    assert codes == {404}
