"""Wave-1 bug-hunt regressions (branch fix/wave1-bug-hunt).

1. Private pool codes are not redeemable player-facing (authz bypass): the
   private flag is enforced at the claim, and only engine callers carrying
   the X-Portal-Secret header may claim a private pool.
2. Non-string pool_name (and other string fields) are rejected on write, and
   the sorted() pool listings survive legacy bad data instead of 500ing.
3. Admin Basic auth checks the username as well as the password, and the
   admin rate limit keys on the client address (not the client-controlled
   browser key), so password guessing is actually throttled.
4. A corrupt configs.json answers admin WRITE routes with the same clean
   503 JSON as the read routes, not a raw 500 HTML page.
5. The PUT /api/admin/pools/<code> response hides the env-derived
   infrastructure fields (Proxmox host/user/token name, internal Guacamole
   URL, server paths) like the save path and GET /api/admin/pools do.

All offline: Proxmox/Guacamole calls are stubbed.
"""
import base64
import json
import time

import pytest

import provision
import server


def _auth(user="admin", password="pw"):
    return {"Authorization": "Basic "
            + base64.b64encode(f"{user}:{password}".encode()).decode()}


def _pool_config(pool, code, name, private):
    return {
        "pool_name": name, "pool_code": code,
        "template_vm_id": 100, "template_vm_access_method": "ssh",
        "template_vm_username": "u", "template_vm_password": "p",
        # dispenser=False: a claim on an exhausted pool answers 404 instead
        # of starting a real provisioning thread in these offline tests.
        "vm_count": 2, "dispenser": False, "private": private,
        "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
        "url_output_file": str(pool),
    }


def _entry(vmid, code, uid):
    return {"vmid": vmid, "student_id": f"student-{vmid}", "uid": uid,
            "claimed": False, "pool_code": code, "access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "expires_at": time.time() + 3600, "created_at": time.time()}


def _provision_body(**overrides):
    body = {
        "pool_name": "Newpool",
        "template_vm_access_method": "ssh",
        "template_vm_id": 100,
        "template_vm_username": "u",
        "template_vm_password": "p",
        "vm_count": 2,
        "guac_link_ttl_seconds": 7200,
    }
    body.update(overrides)
    return body


@pytest.fixture
def portal(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    configs.write_text(json.dumps({
        "PRIV1": _pool_config(pool, "PRIV1", "Ranked", True),
        "PUBL1": _pool_config(pool, "PUBL1", "Open Lab", False),
    }))
    pool.write_text(json.dumps([_entry(401, "PRIV1", "p1"),
                                _entry(402, "PUBL1", "p2")]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    monkeypatch.setattr(server, "MAX_VMS", 2)
    monkeypatch.setattr(server, "jobs",
                        {"provision": None, "destroy": None,
                         "pause": None, "resume": None})
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: "https://guac.example/?token=fresh")
    monkeypatch.setattr(server.limiter, "enabled", False)
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool


def _entries(pool):
    return json.loads(pool.read_text())


def _saved(configs, code):
    return json.loads(configs.read_text())[code]


def _unclaimed(pool):
    return [e for e in _entries(pool) if not e.get("claimed") and not e.get("reserved")]


# --- Fix 1: private pools are engine-only at the claim ----------------------

def test_redeem_refuses_a_private_pool_code_without_the_secret(portal):
    client, _, pool = portal
    resp = client.post("/api/redeem", json={"code": "PRIV1"})
    assert resp.status_code == 404
    assert resp.get_json() == {"detail": "Unknown code."}
    assert len(_unclaimed(pool)) == 2, "nothing may be claimed or reserved"


def test_redeem_refuses_a_lowercase_private_code(portal):
    """normalize_code uppercases; that must not smuggle a private code past
    the check (the live bypass redeemed {"code": "ewdmz"} for pool EWDMZ)."""
    client, _, _ = portal
    assert client.post("/api/redeem", json={"code": "priv1"}).status_code == 404


def test_claim_refuses_a_private_pool_code_without_the_secret(portal):
    client, _, pool = portal
    assert client.post("/api/claim", json={"code": "PRIV1"}).status_code == 404
    assert len(_unclaimed(pool)) == 2


def test_wrong_secret_is_refused_like_no_secret(portal):
    client, _, _ = portal
    headers = {"X-Portal-Secret": "nope"}
    assert client.post("/api/redeem", json={"code": "PRIV1"},
                       headers=headers).status_code == 404
    assert client.post("/api/claim", json={"code": "PRIV1"},
                       headers=headers).status_code == 404


def test_private_code_is_indistinguishable_from_an_unknown_code(portal):
    """No confirmation oracle: a guessed private code answers exactly like a
    bogus one, so the private flag hides the pool's existence, not just its
    listing."""
    client, _, _ = portal
    private = client.post("/api/redeem", json={"code": "PRIV1"})
    bogus = client.post("/api/redeem", json={"code": "ZZZZZ"})
    assert private.status_code == bogus.status_code == 404
    assert private.get_json() == bogus.get_json()


def test_engine_secret_allows_a_private_redeem(portal):
    client, _, pool = portal
    resp = client.post("/api/redeem", json={"code": "PRIV1"},
                       headers={"X-Portal-Secret": "sec"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    claimed = [e for e in _entries(pool) if e.get("claimed")]
    assert [e["pool_code"] for e in claimed] == ["PRIV1"]


def test_engine_secret_allows_a_private_claim(portal):
    client, _, pool = portal
    resp = client.post("/api/claim", json={"code": "PRIV1"},
                       headers={"X-Portal-Secret": "sec"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    claimed = [e for e in _entries(pool) if e.get("claimed")]
    assert [e["pool_code"] for e in claimed] == ["PRIV1"]


def test_public_pool_claim_needs_no_secret(portal):
    """No regression for public pools: code claims stay open to players."""
    client, _, _ = portal
    assert client.post("/api/claim", json={"code": "PUBL1"}).status_code == 200


def test_public_pool_redeem_needs_no_secret(portal):
    client, _, _ = portal
    assert client.post("/api/redeem", json={"code": "PUBL1"}).status_code == 200


def test_no_code_claim_never_hands_out_a_private_vm(portal):
    client, _, pool = portal
    first = client.post("/api/claim", json={})
    assert first.status_code == 200, first.get_data(as_text=True)
    claimed = [e for e in _entries(pool) if e.get("claimed")]
    assert [e["pool_code"] for e in claimed] == ["PUBL1"]
    # The private pool's VM is not offered by the no-code path either.
    second = client.post("/api/claim", json={})
    assert second.status_code == 404
    assert "No VMs available" in second.get_json()["detail"]
    assert len(_unclaimed(pool)) == 1  # only the private VM remains


# --- Fix 2: string fields validated on write; listings stay robust ----------

@pytest.mark.parametrize("bad", [123, 3.5, True, ["x"], {"a": 1}])
def test_put_rejects_a_non_string_pool_name(portal, bad):
    client, configs, _ = portal
    resp = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                      json={"pool_name": bad})
    assert resp.status_code == 400
    assert "pool_name" in resp.get_json()["detail"]
    assert _saved(configs, "PRIV1")["pool_name"] == "Ranked", "nothing stored"
    # The listings that used to 500 on the stored int keep working.
    assert client.get("/api/types").status_code == 200
    assert client.get("/api/admin/pools", headers=_auth()).status_code == 200


def test_provision_rejects_a_non_string_pool_name(portal):
    client, configs, _ = portal
    resp = client.post("/api/admin/provision", headers=_auth(),
                       json=_provision_body(pool_name=123))
    assert resp.status_code == 400
    assert "pool_name" in resp.get_json()["detail"]
    assert set(json.loads(configs.read_text())) == {"PRIV1", "PUBL1"}


def test_put_still_accepts_a_string_pool_name(portal, monkeypatch):
    client, configs, _ = portal
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    resp = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                      json={"pool_name": "Renamed"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _saved(configs, "PRIV1")["pool_name"] == "Renamed"


def test_listings_survive_a_legacy_non_string_name(portal):
    """Read-side defense: a hand-edited/legacy configs.json holding an int
    pool_name must not 500 the public /api/types or the admin pools list."""
    client, configs, _ = portal
    data = json.loads(configs.read_text())
    data["PRIV1"]["pool_name"] = 123
    configs.write_text(json.dumps(data))
    resp = client.get("/api/types")
    assert resp.status_code == 200
    pools = resp.get_json()["pools"]
    names = [p["name"] for p in pools]
    assert all(isinstance(n, str) for n in names), "no non-string name may reach the sort"
    # Anonymous /api/types hides private pools (wave-2 fix), so the int-named
    # private pool is not listed here at all; the public pool still is.
    assert "Open Lab" in names
    # The admin listing still shows the private pool, falling back to its OS
    # label instead of crashing on the int name.
    admin = client.get("/api/admin/pools", headers=_auth())
    assert admin.status_code == 200
    admin_names = [p["name"] for p in admin.get_json()]
    assert all(isinstance(n, str) for n in admin_names)
    assert "Linux" in admin_names


def test_put_can_repair_a_legacy_non_string_name(portal, monkeypatch):
    client, configs, _ = portal
    data = json.loads(configs.read_text())
    data["PRIV1"]["pool_name"] = 123
    configs.write_text(json.dumps(data))
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    # An update that does not touch pool_name is not blocked by the bad value…
    resp = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                      json={"dispenser": True})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    # …and an update that does touch it repairs it.
    resp = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                      json={"pool_name": "Fixed"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _saved(configs, "PRIV1")["pool_name"] == "Fixed"
    assert client.get("/api/types").status_code == 200


# --- Fix 3: admin username check + per-address admin rate limit -------------

def test_admin_auth_rejects_a_wrong_or_empty_username(portal):
    client, _, _ = portal
    assert client.get("/api/admin/pools",
                      headers=_auth("nosuchuser", "pw")).status_code == 401
    assert client.get("/api/admin/pools",
                      headers=_auth("", "pw")).status_code == 401
    assert client.get("/api/admin/pools",
                      headers=_auth("admin", "wrong")).status_code == 401
    assert client.get("/api/admin/pools").status_code == 401


def test_admin_auth_accepts_the_configured_username_and_password(portal):
    client, _, _ = portal
    assert client.get("/api/admin/pools",
                      headers=_auth("admin", "pw")).status_code == 200


def test_admin_username_is_configurable(portal, monkeypatch):
    client, _, _ = portal
    monkeypatch.setattr(server, "ADMIN_USERNAME", "root")
    assert client.get("/api/admin/pools",
                      headers=_auth("root", "pw")).status_code == 200
    assert client.get("/api/admin/pools",
                      headers=_auth("admin", "pw")).status_code == 401


def test_admin_rate_limit_keys_on_the_address(portal, monkeypatch):
    """70 requests rotating the User-Agent used to mint 70 fresh buckets
    (70x401, zero 429 — unthrottled brute-force). Keyed on the address, the
    cap fires regardless of headers or cookies."""
    monkeypatch.setattr(server.limiter, "enabled", True)
    server.limiter.reset()
    try:
        client, _, _ = portal
        codes = [client.get("/api/admin/pools",
                            headers={"User-Agent": f"rot-{i}/1.0"}).status_code
                 for i in range(70)]
        assert codes[:60] == [401] * 60
        assert set(codes[60:]) == {429}
        # A fresh browser identity (new visitor cookie) shares the bucket.
        other = server.app.test_client()
        other.get("/")
        assert other.get("/api/admin/pools").status_code == 429
    finally:
        server.limiter.reset()


# --- Fix 4: corrupt configs.json answers writes with the clean 503 ----------

CORRUPT_DETAIL = ("The portal configuration is unreadable right now. "
                  "Please contact the administrator.")


def test_provision_write_on_corrupt_configs_is_a_clean_503(portal, monkeypatch):
    client, configs, _ = portal
    configs.write_text("{not json")
    # Reach the save: validation passes and the template check is stubbed.
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    resp = client.post("/api/admin/provision", headers=_auth(),
                       json=_provision_body())
    assert resp.status_code == 503
    assert resp.is_json
    assert resp.get_json() == {"detail": CORRUPT_DETAIL}


def test_delete_pool_on_corrupt_configs_is_a_clean_503(portal):
    client, configs, _ = portal
    configs.write_text("{not json")
    resp = client.delete("/api/admin/pools/PRIV1", headers=_auth())
    assert resp.status_code == 503
    assert resp.is_json
    assert resp.get_json() == {"detail": CORRUPT_DETAIL}


def test_write_and_read_routes_agree_on_the_503_shape(portal, monkeypatch):
    client, configs, _ = portal
    configs.write_text("{not json")
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    read = client.get("/api/types")
    provision_resp = client.post("/api/admin/provision", headers=_auth(),
                                 json=_provision_body())
    put = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                     json={"pool_name": "X"})
    delete = client.delete("/api/admin/pools/PRIV1", headers=_auth())
    for resp in (read, provision_resp, put, delete):
        assert resp.status_code == 503
        assert resp.is_json
        assert resp.get_json() == {"detail": CORRUPT_DETAIL}


# --- Fix 5: the PUT response hides infrastructure fields --------------------

def test_put_response_hides_infrastructure_fields(portal, monkeypatch):
    client, _, _ = portal
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    resp = client.put("/api/admin/pools/PRIV1", headers=_auth(),
                      json={"pool_name": "Renamed"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    # The pool's own settings are still returned…
    assert body["pool_name"] == "Renamed"
    assert body["vm_count"] == 2
    assert body["private"] is True
    # …but no env-derived infrastructure or secret field (conftest sets
    # PROXMOX_*/GUACAMOLE_* env vars, so these would appear unfiltered).
    hidden = set(provision.GLOBAL_FIELDS) | set(provision.SECRET_FIELDS)
    leaked = hidden & set(body)
    assert not leaked, f"PUT response leaks infrastructure fields: {leaked}"
