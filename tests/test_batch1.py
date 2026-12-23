"""Batch 1 regressions: admin CSRF guard, destroy marking (no double
destroy), final state rechecks in open/reconnect/validate, corrupt
configs.json handling, and log-rotation permissions. All offline.
"""
import base64
import json
import logging
import os
import stat
import threading
import time

import pytest

import applog
import destroy
import provision
import server


def _auth():
    return {"Authorization": "Basic "
            + base64.b64encode(b"admin:pw").decode()}


@pytest.fixture
def portal(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    configs.write_text(json.dumps({
        "ABCDE": {
            "pool_name": "Tryout", "pool_code": "ABCDE",
            "template_vm_id": 100, "template_vm_access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "vm_count": 2, "dispenser": True, "private": True,
            "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
            "url_output_file": str(pool),
        }
    }))
    pool.write_text(json.dumps([
        {"vmid": 301, "student_id": "tryout-1", "uid": "u1", "claimed": True,
         "url": "https://guac.example/?token=old", "pool_code": "ABCDE",
         "expires_at": time.time() + 3600, "created_at": time.time()},
    ]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(server, "jobs",
                        {"provision": None, "destroy": None,
                         "pause": None, "resume": None})
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: "https://guac.example/?token=fresh")
    server.limiter.enabled = False
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool


# --- Item 1: cross-site admin requests ------------------------------------

def test_cross_site_sec_fetch_site_is_refused(portal):
    client, _, _ = portal
    resp = client.post("/api/admin/lease",
                       headers={**_auth(), "Sec-Fetch-Site": "cross-site"},
                       json={"pool_code": "ABCDE", "seconds": 3600})
    assert resp.status_code == 403


def test_mismatched_origin_is_refused(portal):
    client, _, _ = portal
    resp = client.post("/api/admin/lease",
                       headers={**_auth(), "Origin": "https://evil.example"},
                       json={"pool_code": "ABCDE", "seconds": 3600})
    assert resp.status_code == 403


def test_headerless_and_same_origin_requests_still_work(portal):
    client, _, _ = portal
    # No fetch metadata at all: curl and trusted backends.
    assert client.post("/api/admin/lease", headers=_auth(),
                       json={"pool_code": "ABCDE", "seconds": 3600}).status_code == 200
    # Browser same-origin fetch (Sec-Fetch-Site + matching Origin).
    assert client.post("/api/admin/lease",
                       headers={**_auth(), "Sec-Fetch-Site": "same-origin",
                                "Origin": "http://localhost"},
                       json={"pool_code": "ABCDE", "seconds": 3600}).status_code == 200
    # Older browser: matching Origin alone.
    assert client.post("/api/admin/lease",
                       headers={**_auth(), "Origin": "http://localhost"},
                       json={"pool_code": "ABCDE", "seconds": 3600}).status_code == 200


def test_get_admin_routes_are_not_affected(portal):
    client, _, _ = portal
    resp = client.get("/api/admin/pools",
                      headers={**_auth(), "Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 200


def test_auth_is_still_checked_before_the_csrf_guard(portal):
    client, _, _ = portal
    resp = client.post("/api/admin/lease",
                       headers={"Sec-Fetch-Site": "cross-site"},
                       json={"pool_code": "ABCDE", "seconds": 3600})
    assert resp.status_code == 401


# --- Items 2+3: destroy marking and final state rechecks -------------------

def test_release_marks_destroying_and_repeat_release_is_idempotent(portal, monkeypatch):
    client, _, pool = portal
    started = threading.Event()
    finish = threading.Event()
    calls = []

    def fake_destroy(proxmox, node, vmid, name, log):
        calls.append(vmid)
        started.set()
        finish.wait(5)
        return f"destroyed {vmid}"

    monkeypatch.setattr(destroy, "build_config", lambda: {"proxmox_node": "pve"})
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "destroy_worker", fake_destroy)

    assert client.post("/api/release", json={"uid": "u1"}).status_code == 200
    assert started.wait(5), "destroy thread never ran"
    entry = json.loads(pool.read_text())[0]
    assert entry["released"] is True and entry["destroying"] is True

    # Repeat release while the destroy is in flight: 200, no second destroy.
    assert client.post("/api/release", json={"uid": "u1"}).status_code == 200
    assert calls == [301]

    finish.set()
    deadline = time.time() + 5
    while time.time() < deadline and json.loads(pool.read_text()):
        time.sleep(0.02)
    assert json.loads(pool.read_text()) == []
    # Once the entry is gone a repeat release is an honest 404.
    assert client.post("/api/release", json={"uid": "u1"}).status_code == 404


def test_release_failure_clears_the_mark_for_the_reaper(portal, monkeypatch):
    client, _, pool = portal

    def boom(*args, **kwargs):
        raise RuntimeError("proxmox unreachable")

    monkeypatch.setattr(destroy, "build_config", lambda: {"proxmox_node": "pve"})
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "destroy_worker", boom)

    assert client.post("/api/release", json={"uid": "u1"}).status_code == 200
    deadline = time.time() + 5
    while time.time() < deadline:
        entry = json.loads(pool.read_text())[0]
        if entry.get("released") and "destroying" not in entry:
            break
        time.sleep(0.02)
    entry = json.loads(pool.read_text())[0]
    assert entry["released"] is True
    assert "destroying" not in entry, "mark must be cleared so the reaper retries"


def _teardown_harness(tmp_path, monkeypatch, entries, live_vmids):
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps(entries))
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "list_workshop_vms",
                        lambda proxmox, node: [{"vmid": v, "name": f"workshop-{v}"}
                                               for v in live_vmids])
    destroyed = []
    monkeypatch.setattr(destroy, "destroy_worker",
                        lambda proxmox, node, vmid, name, log:
                        destroyed.append(vmid) or f"destroyed {vmid}")
    return pool, destroyed


def test_reaper_skips_vms_already_marked_destroying(tmp_path, monkeypatch):
    now = time.time()
    entries = [
        {"vmid": 301, "pool_code": "ABCDE", "expires_at": now - 60,
         "destroying": True},  # another pass owns this mark
        {"vmid": 302, "pool_code": "ABCDE", "expires_at": now - 60},
    ]
    pool, destroyed = _teardown_harness(tmp_path, monkeypatch, entries, [301, 302])
    destroy.run_teardown({"url_output_file": str(pool), "proxmox_node": "pve"},
                         mode="expired")
    assert destroyed == [302]
    remaining = json.loads(pool.read_text())
    assert [e["vmid"] for e in remaining] == [301]
    assert remaining[0]["destroying"] is True, "other pass's mark must survive"


def test_teardown_clears_only_its_own_marks_even_on_failure(tmp_path, monkeypatch):
    now = time.time()
    entries = [
        {"vmid": 301, "pool_code": "ABCDE", "expires_at": now - 60,
         "destroying": True},  # another pass
        {"vmid": 302, "pool_code": "ABCDE", "expires_at": now - 60},  # this pass
    ]
    pool, _ = _teardown_harness(tmp_path, monkeypatch, entries, [301, 302])

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(destroy, "destroy_worker", boom)
    destroy.run_teardown({"url_output_file": str(pool), "proxmox_node": "pve"},
                         mode="expired")
    remaining = {e["vmid"]: e for e in json.loads(pool.read_text())}
    assert "destroying" not in remaining[302], "own mark cleared despite failure"
    assert remaining[301]["destroying"] is True, "other pass's mark kept"


def _inject_release(monkeypatch, uid):
    """Simulate a release landing between a route's initial read and its
    final poolstore.update: the first update of the request sees the entry
    as released."""
    real_update = server.poolstore.update
    injected = []

    def sneaky(path, fn, factory=list):
        def wrapped(entries):
            if not injected:
                injected.append(True)
                entries = [dict(e, released=True, expires_at=time.time())
                           if e.get("uid") == uid else e for e in entries]
            return fn(entries)
        return real_update(path, wrapped, factory)

    monkeypatch.setattr(server.poolstore, "update", sneaky)


def test_open_rechecks_state_after_minting(portal, monkeypatch):
    client, _, _ = portal
    _inject_release(monkeypatch, "u1")
    resp = client.post("/api/open/u1")
    assert resp.status_code == 410
    assert resp.get_json()["valid"] is False


def test_reconnect_rechecks_state_after_minting(portal, monkeypatch):
    client, _, _ = portal
    _inject_release(monkeypatch, "u1")
    resp = client.post("/api/reconnect", json={"uid": "u1"})
    assert resp.status_code == 410
    assert resp.get_json()["valid"] is False


def test_validate_rechecks_state_after_minting(portal, monkeypatch):
    client, _, _ = portal
    _inject_release(monkeypatch, "u1")
    resp = client.post("/api/validate", json={"uid": "u1"})
    assert resp.status_code == 200
    assert resp.get_json()["valid"] is False


def test_open_refuses_a_destroying_vm(portal):
    client, _, pool = portal
    entries = json.loads(pool.read_text())
    entries[0]["destroying"] = True
    pool.write_text(json.dumps(entries))
    resp = client.post("/api/open/u1")
    assert resp.status_code == 410
    assert resp.get_json()["valid"] is False


# --- Item 4: corrupt configs.json ------------------------------------------

def test_load_configs_raises_on_corruption(portal):
    _, configs, _ = portal
    configs.write_text("{not json")
    with pytest.raises(server.ConfigsCorruptError):
        server.load_configs()


def test_corrupt_configs_return_503_not_empty_pool(portal):
    client, configs, _ = portal
    configs.write_text("{not json")
    assert client.get("/api/types").status_code == 503
    assert client.post("/api/claim", json={"code": "ABCDE"}).status_code == 503
    assert client.get("/api/admin/pools", headers=_auth()).status_code == 503


def test_missing_configs_still_reads_as_empty(portal):
    client, configs, _ = portal
    configs.unlink()
    assert client.get("/api/types").status_code == 200


def test_startup_refuses_a_corrupt_configs_file(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    configs.write_text("{not json")
    pool = tmp_path / "pool.json"
    pool.write_text("[]")
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "REAP_INTERVAL_SECONDS", 0)
    with pytest.raises(SystemExit):
        server.startup()


# --- Item 5: log rotation keeps 0600 ---------------------------------------

def test_log_rotation_keeps_0600(tmp_path):
    logfile = tmp_path / "server.log"
    handler = applog._SecureRotatingFileHandler(str(logfile), maxBytes=300,
                                                 backupCount=2)
    os.chmod(logfile, 0o600)  # what applog does at startup
    logger = logging.getLogger("batch1-rotation-test")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        for _ in range(100):
            logger.info("x" * 40)
    finally:
        handler.close()
        logger.removeHandler(handler)
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
    assert modes, "no log files were written"
    assert all(m == 0o600 for m in modes.values()), modes
