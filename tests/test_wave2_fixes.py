"""Wave-2 bug-hunt regressions (branch fix/wave1-bug-hunt).

1. RDP connections mint with security "tls" by default: guacd's bundled
   FreeRDP 2.11.7 aborts mid-CredSSP against WS2022 and mislabels the fatal
   TLS alert as "Credentials expired" (packet-capture verified; a wrong
   password gives the byte-identical error, a TLS logon with the same
   credentials works). Per-pool override via guac_security; non-RDP
   protocols carry no security parameter.
2. guac_link_ttl_seconds minimum covers the claim grace (120s): shorter
   leases expired before a claim could complete (available=0 forever).
3. build_config rejects bool/float int-fields instead of laundering them
   through int() (vm_count=true was accepted as 1; 2.9 truncated to 2).
4. A corrupt pool.json answers public routes with the same clean 503 JSON
   as a corrupt configs.json, not a 500 HTML page.
5. 429 responses carry Retry-After.
6. Anonymous /api/types no longer lists private pools (names, availability,
   codes); the engine's secret header still sees them.

All offline: Proxmox/Guacamole calls are stubbed.
"""
import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest

import provision
import server


def _auth(user="admin", password="pw"):
    return {"Authorization": "Basic "
            + base64.b64encode(f"{user}:{password}".encode()).decode()}


def _pool_config(pool, code, name, private, **over):
    cfg = {
        "pool_name": name, "pool_code": code,
        "template_vm_id": 100, "template_vm_access_method": "ssh",
        "template_vm_username": "u", "template_vm_password": "p",
        # dispenser=False: a claim on an exhausted pool answers 404 instead
        # of starting a real provisioning thread in these offline tests.
        "vm_count": 2, "dispenser": False, "private": private,
        "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
        "url_output_file": str(pool),
    }
    cfg.update(over)
    return cfg


def _entry(vmid, code, uid):
    return {"vmid": vmid, "student_id": f"student-{vmid}", "uid": uid,
            "claimed": False, "pool_code": code, "access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "expires_at": time.time() + 3600, "created_at": time.time()}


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


# --- 1: RDP tokens default to TLS security ---------------------------------

def _guac_config(**over):
    cfg = provision.build_config({
        "template_vm_access_method": "rdp",
        "template_vm_id": 100,
        "template_vm_username": "u",
        "template_vm_password": "p",
        "guac_link_ttl_seconds": 7200,
        "vm_count": 1,
    })
    cfg.update(over)
    return cfg


def _mint_payload(monkeypatch, config):
    """Capture and decrypt the token payload generate_guac_url posts."""
    captured = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"authToken": "tok"}

    def fake_post(url, data=None, timeout=None):
        captured["data"] = data["data"]
        return _Resp()

    monkeypatch.setattr(provision.requests, "post", fake_post)
    url, _expires = provision.generate_guac_url(config, "10.0.0.5", "student-1")
    assert url.endswith("token=tok")

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    raw = base64.b64decode(captured["data"])
    key = bytes.fromhex(config["guacamole_key"])
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    payload = padded[:-padded[-1]]
    sig, body = payload[:32], payload[32:]
    assert hmac.new(key, body, hashlib.sha256).digest() == sig
    return json.loads(body.decode())


def _params(payload):
    return next(iter(payload["connections"].values()))["parameters"]


def test_rdp_tokens_default_to_tls_security(monkeypatch):
    assert _params(_mint_payload(monkeypatch, _guac_config()))["security"] == "tls"


def test_rdp_security_is_per_pool_overridable(monkeypatch):
    payload = _mint_payload(monkeypatch, _guac_config(guac_security="nla"))
    assert _params(payload)["security"] == "nla"


def test_non_rdp_tokens_carry_no_security_parameter(monkeypatch):
    config = _guac_config(template_vm_access_method="ssh")
    assert "security" not in _params(_mint_payload(monkeypatch, config))


# --- 2: the TTL minimum covers the claim grace ------------------------------

def test_ttl_minimum_covers_the_claim_grace():
    assert provision.GUAC_LINK_TTL_MIN >= 120
    with pytest.raises(ValueError):
        provision.require_config_ranges(
            {"vm_count": 1, "guac_link_ttl_seconds": 60}, max_vm_count=10)
    provision.require_config_ranges(
        {"vm_count": 1, "guac_link_ttl_seconds": 120}, max_vm_count=10)


def test_entry_ttl_clamps_legacy_short_leases(portal):
    client, configs, _ = portal
    data = json.loads(configs.read_text())
    data["PUBL1"]["guac_link_ttl_seconds"] = 60
    configs.write_text(json.dumps(data))
    assert server.entry_ttl({"pool_code": "PUBL1"}) == 120


# --- 3: int fields are not laundered through int() ---------------------------

@pytest.mark.parametrize("bad", [True, False, 2.9, 0.5])
def test_build_config_rejects_non_integer_int_fields(bad):
    with pytest.raises(ValueError):
        provision.build_config({"vm_count": bad})


def test_build_config_still_coerces_numeric_strings_and_ints():
    assert provision.build_config({"vm_count": "5"})["vm_count"] == 5
    assert provision.build_config({"vm_count": 3})["vm_count"] == 3


def test_put_rejects_a_bool_vm_count(portal):
    client, _, _ = portal
    resp = client.put("/api/admin/pools/PUBL1", headers=_auth(),
                      json={"vm_count": True})
    assert resp.status_code == 400
    assert resp.is_json


def test_put_rejects_a_float_vm_count(portal):
    client, _, _ = portal
    resp = client.put("/api/admin/pools/PUBL1", headers=_auth(),
                      json={"vm_count": 2.9})
    assert resp.status_code == 400


# --- 4: a corrupt pool.json is a clean 503, not a 500 HTML page --------------

POOL_CORRUPT_DETAIL = {
    "detail": "The portal's VM pool state is unreadable right now. "
              "Please contact the administrator."}


def test_public_routes_answer_a_clean_503_on_corrupt_pool_file(portal):
    client, _, pool = portal
    pool.write_text("{not json")
    responses = [
        client.get("/api/types"),
        client.post("/api/claim", json={"code": "PUBL1"}),
        client.post("/api/redeem", json={"code": "PUBL1"}),
    ]
    for resp in responses:
        assert resp.status_code == 503, resp.get_data(as_text=True)[:200]
        assert resp.is_json
        assert resp.get_json() == POOL_CORRUPT_DETAIL


# --- 5: 429 responses carry Retry-After --------------------------------------

def test_rate_limit_response_carries_retry_after(portal):
    client, _, _ = portal
    with server.app.test_request_context():
        resp = server.rate_limited(SimpleNamespace())
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"


def test_rate_limit_response_uses_the_exception_retry_after(portal):
    client, _, _ = portal
    with server.app.test_request_context():
        resp = server.rate_limited(SimpleNamespace(retry_after=17))
    assert resp.headers["Retry-After"] == "17"


# --- 6: /api/types hides private pools from anonymous visitors ---------------

def test_types_hides_private_pools_from_anonymous_visitors(portal):
    client, _, _ = portal
    resp = client.get("/api/types")
    assert resp.status_code == 200
    pools = {p["name"]: p for p in resp.get_json()["pools"]}
    assert sorted(pools) == ["Open Lab"]
    assert pools["Open Lab"]["code"] == "PUBL1"
    assert pools["Open Lab"]["available"] == 1


def test_types_shows_private_pools_to_the_engine(portal):
    client, _, _ = portal
    resp = client.get("/api/types", headers={"X-Portal-Secret": "sec"})
    assert resp.status_code == 200
    pools = {p["name"]: p for p in resp.get_json()["pools"]}
    assert sorted(pools) == ["Open Lab", "Ranked"]
    assert pools["Ranked"]["code"] is None  # private: code never echoed
    assert pools["Ranked"]["available"] == 1
