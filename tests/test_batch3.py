"""Batch 3 regressions: server-side per-visitor VM cap (item 14), destroy-all
logging of untracked VMs (item 15), VERIFY_SSL parsing + startup warning
(item 16). All offline.
"""
import json
import logging
import time

import pytest

import destroy
import provision
import server


@pytest.fixture
def portal(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    configs.write_text(json.dumps({
        "ABCDE": {
            "pool_name": "Tryout", "pool_code": "ABCDE",
            "template_vm_id": 100, "template_vm_access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "vm_count": 4, "dispenser": True, "private": False,
            "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
            "url_output_file": str(pool),
        }
    }))
    pool.write_text(json.dumps([
        {"vmid": 300 + i, "student_id": f"tryout-{i}", "uid": f"u{i}",
         "claimed": False, "pool_code": "ABCDE", "access_method": "ssh",
         "template_vm_username": "u", "template_vm_password": "p",
         "expires_at": time.time() + 3600, "created_at": time.time()}
        for i in range(1, 5)
    ]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(server, "MAX_VMS", 2)
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: "https://guac.example/?token=fresh")
    server.limiter.enabled = False
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool


def _browser():
    """A client that loaded the portal page, so it carries a visitor cookie
    (and therefore its own claim-counting identity)."""
    client = server.app.test_client()
    client.get("/")
    return client


def _claim(client, headers=None):
    return client.post("/api/claim", json={"code": "ABCDE"}, headers=headers or {})


def _entries(pool):
    return json.loads(pool.read_text())


# --- Item 14: per-visitor VM cap -------------------------------------------

def test_cap_is_per_visitor_and_claimant_is_stamped(portal):
    _, _, pool = portal
    first, second = _browser(), _browser()
    assert _claim(first).status_code == 200
    assert _claim(first).status_code == 200
    resp = _claim(first)
    assert resp.status_code == 403
    assert "Release one" in resp.get_json()["detail"]

    claimed = [e for e in _entries(pool) if e.get("claimed")]
    assert len(claimed) == 2
    assert all(e.get("claimant") for e in claimed), "claimant must be stamped"
    assert len({e["claimant"] for e in claimed}) == 1, "same visitor, one identity"

    # A different browser (new visitor cookie) has its own allowance; this is
    # also the accepted cookie-clearing bypass of the soft limit.
    assert _claim(second).status_code == 200


def test_no_code_claim_path_enforces_the_cap_too(portal):
    client = _browser()
    assert client.post("/api/claim", json={}).status_code == 200
    assert client.post("/api/claim", json={}).status_code == 200
    assert client.post("/api/claim", json={}).status_code == 403


def test_trusted_backend_is_exempt_and_unstamped(portal, monkeypatch):
    _, _, pool = portal
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    client = _browser()
    headers = {"X-Portal-Secret": "sec"}
    codes = [_claim(client, headers=headers).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 200], "backend claims are not capped"
    claimed = [e for e in _entries(pool) if e.get("claimed")]
    assert all("claimant" not in e for e in claimed)


def test_replacement_inherits_the_old_machines_claimant(portal):
    _, _, pool = portal
    client = _browser()
    assert _claim(client).status_code == 200
    entries = _entries(pool)
    old = next(e for e in entries if e.get("claimed"))
    key = old["claimant"]
    old["expires_at"] = time.time() - 1  # expire the claimed machine
    pool.write_text(json.dumps(entries))

    resp = client.post("/api/validate", json={"uid": old["uid"]})
    assert resp.status_code == 200
    entries = _entries(pool)
    retired = next(e for e in entries if e["uid"] == old["uid"])
    assert retired["retired"] is True and retired["claimed"] is False
    replacement = next(e for e in entries if e.get("claimed"))
    assert replacement["uid"] != old["uid"]
    assert replacement["claimant"] == key, "swap must not change the visitor's count"


# --- Item 15: destroy-all logs untracked VMs --------------------------------

def test_destroy_all_logs_untracked_vms(tmp_path, monkeypatch):
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps([{"vmid": 301, "pool_code": "ABCDE"}]))
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "list_workshop_vms",
                        lambda proxmox, node: [{"vmid": 301, "name": "workshop-a"},
                                               {"vmid": 302, "name": "workshop-b"}])
    destroyed = []
    monkeypatch.setattr(destroy, "destroy_worker",
                        lambda proxmox, node, vmid, name, log:
                        destroyed.append(vmid) or "ok")
    logs = []
    destroy.run_teardown({"url_output_file": str(pool), "proxmox_node": "pve"},
                         mode="all", log=logs.append)
    assert destroyed == [301], "untracked VMs are still left alone"
    assert any("302" in line and "not tracked" in line for line in logs), logs


# --- Item 16: VERIFY_SSL parsing and startup warning ------------------------

def test_parse_verify_ssl():
    assert provision._parse_verify_ssl("true") is True
    assert provision._parse_verify_ssl("1") is True
    assert provision._parse_verify_ssl("YES") is True
    assert provision._parse_verify_ssl("false") is False
    assert provision._parse_verify_ssl("0") is False
    assert provision._parse_verify_ssl("no") is False
    assert provision._parse_verify_ssl("") is False
    assert provision._parse_verify_ssl(None) is False
    assert (provision._parse_verify_ssl("/etc/ssl/certs/proxmox-ca.pem")
            == "/etc/ssl/certs/proxmox-ca.pem")


def test_get_proxmox_client_passes_verify_ssl_through(monkeypatch):
    captured = {}

    class FakeAPI:
        def __init__(self, host, **kwargs):
            captured.update(kwargs)
            self._store = {"base_url": "https://x"}

    monkeypatch.setattr(provision, "ProxmoxAPI", FakeAPI)
    config = provision.build_config({})
    monkeypatch.setattr(provision, "VERIFY_SSL", "/tmp/ca.pem")
    provision.get_proxmox_client(config)
    assert captured["verify_ssl"] == "/tmp/ca.pem"
    monkeypatch.setattr(provision, "VERIFY_SSL", True)
    provision.get_proxmox_client(config)
    assert captured["verify_ssl"] is True


def test_startup_warns_when_tls_verification_is_disabled(tmp_path, monkeypatch, caplog):
    configs = tmp_path / "configs.json"
    configs.write_text("{}")
    pool = tmp_path / "pool.json"
    pool.write_text("[]")
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "REAP_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(provision, "VERIFY_SSL", False)
    with caplog.at_level(logging.WARNING, logger="app"):
        server.startup()
    assert any("TLS verification is DISABLED" in r.getMessage()
               for r in caplog.records), caplog.text
