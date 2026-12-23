"""Lease model: a VM lives until its ``expires_at``; a caller can renew it.

A claim gets the pool's lifetime (``guac_link_ttl_seconds``, 2 h default). A
caller that intends to keep the VM in use renews its lease through
``POST /api/admin/lease``; the deadline is monotone (a renewal never shortens
it). The reaper destroys whatever is past its deadline; the Guacamole session
minted for a VM never outlives the lease it was minted under.
"""
import base64
import contextlib
import json
import time

import pytest

import destroy
import provision
import server


@contextlib.contextmanager
def _portal(tmp_path, monkeypatch, *, pool_ttl=7200, entries=None):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    configs.write_text(json.dumps({
        "ABCDE": {
            "pool_name": "Tryout", "pool_code": "ABCDE",
            "template_vm_id": 100, "template_vm_access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "vm_count": 2, "dispenser": True, "private": True,
            "guac_link_ttl_seconds": pool_ttl, "proxmox_node": "pve",
            "url_output_file": str(pool),
        }
    }))
    pool.write_text(json.dumps(entries if entries is not None else [
        {"vmid": 301, "student_id": "tryout-1", "uid": "u1", "claimed": False,
         "pool_code": "ABCDE", "expires_at": time.time() + pool_ttl,
         "created_at": time.time()},
        {"vmid": 302, "student_id": "tryout-2", "uid": "u2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": time.time() + pool_ttl,
         "created_at": time.time()},
    ]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    # The fixture pool is private, so claims stand in for engine calls and
    # carry the shared secret (player-facing claims of private pools are
    # refused — see tests/test_wave1_fixes.py).
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    monkeypatch.setattr(server, "jobs",
                        {"provision": None, "destroy": None,
                         "pause": None, "resume": None})
    minted = []
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: minted.append(ttl)
                        or "https://guac.example/?token=t")
    server.limiter.enabled = False
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool, minted


def _auth():
    return {"Authorization": "Basic "
            + base64.b64encode(b"admin:pw").decode()}


def _entries(pool):
    return json.loads(pool.read_text())


def _claim(client, **body):
    resp = client.post("/api/claim", json={"code": "ABCDE", **body},
                       headers={"X-Portal-Secret": "sec"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def _lease(client, **body):
    return client.post("/api/admin/lease", headers=_auth(), json=body)


def test_claim_gets_the_pool_lifetime(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        before = time.time()
        body = _claim(client)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["expires_at"] >= before + 7200 - 5
        assert body["expires_at"] == pytest.approx(entry["expires_at"])
        assert minted == [7200]
        assert "claim_ttl_seconds" not in entry


def test_old_min_ttl_seconds_field_is_ignored(tmp_path, monkeypatch):
    """An old caller still sending min_ttl_seconds gets the pool lifetime."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, _minted):
        _claim(client, min_ttl_seconds=365 * 24 * 3600)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["expires_at"] <= time.time() + 7200 + 5


def test_lease_renewal_raises_the_deadline_and_the_mint(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        body = _claim(client)
        uid = body["uid"]
        out = _lease(client, uids=[uid], seconds=10800)
        assert out.status_code == 200, out.get_data(as_text=True)
        assert out.get_json()["renewed"] == 1
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["expires_at"] >= time.time() + 10800 - 5
        minted.clear()
        assert client.post(f"/api/open/{uid}").get_json()["valid"] is True
        assert minted and minted[0] > 10000


def test_lease_never_shortens_a_deadline(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, _minted):
        body = _claim(client)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        deadline = entry["expires_at"]
        _lease(client, uids=[body["uid"]], seconds=60)
        assert next(e for e in _entries(pool)
                    if e.get("claimed"))["expires_at"] == deadline


def test_lease_by_pool_code_covers_idle_vms(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, _minted):
        out = _lease(client, pool_code="ABCDE", seconds=14400)
        assert out.status_code == 200
        assert out.get_json()["renewed"] == 2
        assert all(e["expires_at"] >= time.time() + 14400 - 5
                   for e in _entries(pool))


def test_lease_skips_released_and_destroying(tmp_path, monkeypatch):
    now = time.time()
    entries = [
        {"vmid": 301, "uid": "u1", "claimed": True, "released": True,
         "pool_code": "ABCDE", "expires_at": now},
        {"vmid": 302, "uid": "u2", "claimed": True, "destroying": True,
         "pool_code": "ABCDE", "expires_at": now + 100},
    ]
    with _portal(tmp_path, monkeypatch, entries=entries) as (client, _c, pool,
                                                              _minted):
        out = _lease(client, pool_code="ABCDE", seconds=3600)
        assert out.get_json()["renewed"] == 0
        assert [e["expires_at"] for e in _entries(pool)] == [now, now + 100]


def test_lease_requires_auth_and_valid_input(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, _pool, _minted):
        assert client.post("/api/admin/lease",
                           json={"pool_code": "ABCDE", "seconds": 3600}).status_code == 401
        assert _lease(client, seconds=3600).status_code == 400
        assert _lease(client, pool_code="ABCDE", seconds=5).status_code == 400
        assert _lease(client, pool_code="ABCDE", seconds=10 ** 9).status_code == 400
        assert _lease(client, pool_code="ABCDE", seconds="3600").status_code == 400
        assert _lease(client, pool_code="ABCDE", seconds=True).status_code == 400
        assert _lease(client, pool_code="ABCDE", seconds=3600,
                      uids="notalist").status_code == 400


def test_open_mints_remaining_lease_without_extending_it(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        body = _claim(client)
        uid = body["uid"]
        deadline = next(e for e in _entries(pool)
                        if e.get("claimed"))["expires_at"]
        minted.clear()
        assert client.post(f"/api/open/{uid}").get_json()["valid"] is True
        assert minted and 0 < minted[0] <= 7200
        assert next(e for e in _entries(pool)
                    if e.get("claimed"))["expires_at"] == deadline


def test_replacement_box_gets_the_pool_lifetime(tmp_path, monkeypatch):
    now = time.time()
    entries = [
        {"vmid": 301, "student_id": "tryout-1", "uid": "gone", "claimed": True,
         "pool_code": "ABCDE", "expires_at": now - 10,
         "url": "https://guac.example/?token=old"},
        {"vmid": 302, "student_id": "tryout-2", "uid": "u2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": now + 7200},
    ]
    with _portal(tmp_path, monkeypatch,
                 entries=entries) as (client, _c, pool, minted):
        body = client.post("/api/validate", json={"uid": "gone"}).get_json()
        assert body["valid"] is False and body["expired"] is True
        replacement = next(e for e in _entries(pool) if e["vmid"] == 302)
        assert minted == [7200]
        assert replacement["expires_at"] >= now + 7200 - 5


def test_reaper_destroys_only_past_the_lease(tmp_path, monkeypatch):
    now = time.time()
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps([
        {"vmid": 1038, "student_id": "tryout-1", "claimed": True,
         "pool_code": "ABCDE", "expires_at": now + 3600},
        {"vmid": 1039, "student_id": "tryout-2", "claimed": True,
         "pool_code": "ABCDE", "expires_at": now - 60},
    ]))
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "list_workshop_vms",
                        lambda proxmox, node: [{"vmid": 1038, "name": "a"},
                                               {"vmid": 1039, "name": "b"}])
    destroyed = []
    monkeypatch.setattr(destroy, "destroy_worker",
                        lambda proxmox, node, vmid, name, log:
                        destroyed.append(vmid) or f"destroyed {vmid}")
    results = destroy.run_teardown({"url_output_file": str(pool),
                                    "proxmox_node": "pve"}, mode="expired")
    assert destroyed == [1039]
    assert results == ["destroyed 1039"]
    assert [e["vmid"] for e in json.loads(pool.read_text())] == [1038]


def test_admin_extend_raises_the_deadline(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        body = _claim(client)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        vmid = entry["vmid"]
        assert client.post("/api/admin/extend", headers=_auth(),
                           json={"vmid": vmid, "hours": 3}).status_code == 200
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["expires_at"] > time.time() + 3 * 3600
        minted.clear()
        assert client.post(f"/api/open/{body['uid']}").get_json()["valid"] is True
        assert minted and minted[0] > 3 * 3600


def test_pool_ttl_is_configurable_without_a_min_ttl_alias(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, configs, _pool, _minted):
        # The PUT re-validates the template against Proxmox; stay hermetic.
        monkeypatch.setattr(server, "template_check_error", lambda config: None)
        out = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                         json={"guac_link_ttl_seconds": 14400})
        assert out.status_code == 200, out.get_data(as_text=True)
        cfg = json.loads(configs.read_text())["ABCDE"]
        assert cfg["guac_link_ttl_seconds"] == 14400
        assert "min_ttl_seconds" not in cfg
