"""Wave-4b regressions (branch fix/wave1-bug-hunt).

Admin PUT /api/admin/pools/<code> could set guac_security but never clear
it: the overrides filter dropped None/"" for every key, so PUT
{"guac_security": null} was a silent no-op and the value stayed "nla"
(found live by the NLA verification run; restored to "tls" as a
functionally-equivalent workaround). Now guac_security and
template_vm_domain are clearable via explicit null/empty, which build_config
turns back into the default (None -> TLS default / no domain). Null on any
other field is still ignored, preserving the old merge behavior.

All offline: Proxmox/template checks are stubbed.
"""
import base64
import json

import pytest

import provision
import server


def _auth(user="admin", password="pw"):
    return {"Authorization": "Basic "
            + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def admin_portal(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    configs.write_text(json.dumps({
        "POOL1": {
            "pool_name": "Open Lab", "pool_code": "POOL1",
            "template_vm_id": 100, "template_vm_access_method": "rdp",
            "template_vm_username": "u", "template_vm_password": "p",
            "vm_count": 2, "dispenser": False, "private": False,
            "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
            "url_output_file": str(pool),
            "guac_security": "nla",
        },
    }))
    pool.write_text(json.dumps([]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    monkeypatch.setattr(server, "MAX_VMS", 2)
    monkeypatch.setattr(server, "jobs",
                        {"provision": None, "destroy": None,
                         "pause": None, "resume": None})
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: "https://guac.example/?token=fresh")
    monkeypatch.setattr(server.limiter, "enabled", False)
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool


def test_admin_put_can_clear_guac_security_to_null(admin_portal):
    client, configs, _ = admin_portal
    r = client.put("/api/admin/pools/POOL1", json={"guac_security": None},
                   headers=_auth())
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["guac_security"] is None
    saved = json.loads(configs.read_text())["POOL1"]
    assert saved["guac_security"] is None
    # other fields preserved by the merge
    assert saved["template_vm_username"] == "u"
    assert saved["pool_name"] == "Open Lab"


def test_admin_put_can_clear_guac_security_with_empty_string(admin_portal):
    client, configs, _ = admin_portal
    r = client.put("/api/admin/pools/POOL1", json={"guac_security": ""},
                   headers=_auth())
    assert r.status_code == 200, r.get_data(as_text=True)
    assert not json.loads(configs.read_text())["POOL1"]["guac_security"]


def test_admin_put_still_sets_guac_security(admin_portal):
    client, configs, _ = admin_portal
    r = client.put("/api/admin/pools/POOL1", json={"guac_security": "tls"},
                   headers=_auth())
    assert r.status_code == 200, r.get_data(as_text=True)
    assert json.loads(configs.read_text())["POOL1"]["guac_security"] == "tls"


def test_admin_put_null_on_non_clearable_field_is_still_ignored(admin_portal):
    client, configs, _ = admin_portal
    before = json.loads(configs.read_text())["POOL1"]["pool_name"]
    r = client.put("/api/admin/pools/POOL1", json={"pool_name": None},
                   headers=_auth())
    assert r.status_code == 200, r.get_data(as_text=True)
    assert json.loads(configs.read_text())["POOL1"]["pool_name"] == before


def test_cleared_guac_security_mints_tls_default(admin_portal, monkeypatch):
    """After clearing, the server mint wrapper falls back to the TLS default."""
    client, configs, _ = admin_portal
    r = client.put("/api/admin/pools/POOL1", json={"guac_security": None},
                   headers=_auth())
    assert r.status_code == 200
    captured = {}

    def fake_mint(entry, ttl, **kw):
        captured["entry"] = entry
        return "url"

    monkeypatch.setattr(provision, "mint_session_url", fake_mint)
    entry = {"vmid": 1, "pool_code": "POOL1", "guac_security": "nla"}
    server.mint_session_url(entry, 7200)
    assert not captured["entry"]["guac_security"]
