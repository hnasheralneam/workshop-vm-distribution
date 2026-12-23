"""Batch 2 regressions: strict request bodies, numeric caps, redeploy
rollback, prebind attach retry, retryable replacement, bounded growth
(tickets, job logs, stale tmp files) and setup.sh checkout verification.
All offline.
"""
import base64
import contextlib
import json
import os
import shlex
import subprocess
import time

import pytest

import poolstore
import provision
import server
from test_setup_env import SETUP_SH, _extract_function


def _auth():
    return {"Authorization": "Basic "
            + base64.b64encode(b"admin:pw").decode()}


@contextlib.contextmanager
def _portal(tmp_path, monkeypatch, *, config_overrides=None, entries=None):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    config = {
        "pool_name": "Tryout", "pool_code": "ABCDE",
        "template_vm_id": 100, "template_vm_access_method": "ssh",
        "template_vm_username": "u", "template_vm_password": "p",
        "vm_count": 2, "dispenser": True, "private": True,
        "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
        "url_output_file": str(pool),
    }
    config.update(config_overrides or {})
    configs.write_text(json.dumps({"ABCDE": config}))
    pool.write_text(json.dumps(entries if entries is not None else [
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
    monkeypatch.setattr(server, "redeem_tickets", {})
    monkeypatch.setattr(server, "ticket_drop_at", {})
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl, **kw: "https://guac.example/?token=fresh")
    server.limiter.enabled = False
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool


@pytest.fixture
def portal(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as portal:
        yield portal


def _entries(pool):
    return json.loads(pool.read_text())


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


def _expired_entries():
    now = time.time()
    return [
        {"vmid": 301, "student_id": "tryout-1", "uid": "gone", "claimed": True,
         "url": "https://guac.example/?token=old", "pool_code": "ABCDE",
         "expires_at": now - 10, "created_at": now - 7200},
        {"vmid": 302, "student_id": "tryout-2", "uid": "u2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": now + 7200, "created_at": now},
    ]


# --- Item 7: strict request bodies -----------------------------------------

def test_malformed_json_body_is_400(portal):
    client, _, _ = portal
    resp = client.post("/api/validate", data="{not json",
                       content_type="application/json")
    assert resp.status_code == 400
    assert resp.is_json


def test_non_object_json_body_is_400(portal):
    client, _, _ = portal
    for payload in ("[1, 2]", '"text"', "123", "null"):
        resp = client.post("/api/validate", data=payload,
                           content_type="application/json")
        assert resp.status_code == 400, payload


def test_non_json_content_type_body_is_400(portal):
    client, _, _ = portal
    resp = client.post("/api/validate", data="uid=u1",
                       content_type="application/x-www-form-urlencoded")
    assert resp.status_code == 400


def test_oversized_body_is_413(portal):
    client, _, _ = portal
    resp = client.post("/api/validate",
                       data=b'{"uid": "' + b"x" * (70 * 1024) + b'"}',
                       content_type="application/json")
    assert resp.status_code == 413
    assert resp.is_json


def test_empty_body_post_still_works(portal):
    client, _, _ = portal
    # /api/open/<uid> is a body-less POST.
    resp = client.post("/api/open/u1")
    assert resp.status_code == 200
    assert resp.get_json()["valid"] is True
    # An admin POST with no body at all still parses as {}.
    resp = client.post("/api/admin/pools/ABCDE/resume", headers=_auth())
    assert resp.status_code == 200
    assert resp.get_json()["already"] is True


def test_non_finite_numbers_are_rejected(portal):
    client, _, _ = portal
    # Top-level Infinity (the test client dumps it as the literal Infinity).
    resp = client.post("/api/admin/extend", headers=_auth(),
                       json={"vmid": 301, "hours": float("inf")})
    assert resp.status_code == 400
    # Nested NaN anywhere in the body.
    resp = client.post("/api/validate",
                       json={"uid": "u1", "extra": {"deep": [float("nan")]}})
    assert resp.status_code == 400
    # The old int(Infinity) OverflowError 500 in admin_redeploy is now a 400.
    resp = client.post("/api/admin/redeploy", headers=_auth(),
                       json={"code": "ABCDE", "count": float("inf")})
    assert resp.status_code == 400


# --- Item 8: numeric caps ---------------------------------------------------

def test_provision_rejects_vm_count_out_of_range(portal):
    client, _, _ = portal
    for bad in (0, server.MAX_VM_COUNT + 1):
        resp = client.post("/api/admin/provision", headers=_auth(),
                           json=_provision_body(vm_count=bad))
        assert resp.status_code == 400, bad
        assert "vm_count" in resp.get_json()["detail"]


def test_provision_accepts_vm_count_at_the_cap(portal, monkeypatch):
    client, _, _ = portal
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    monkeypatch.setattr(provision, "run_parallel_provisioning",
                        lambda *a, **kw: [])
    resp = client.post("/api/admin/provision", headers=_auth(),
                       json=_provision_body(vm_count=server.MAX_VM_COUNT))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert "job_id" in resp.get_json()


def test_update_pool_rejects_vm_count_override_out_of_range(portal, monkeypatch):
    client, configs, _ = portal
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    for bad in (0, server.MAX_VM_COUNT + 1):
        resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                          json={"vm_count": bad})
        assert resp.status_code == 400, bad
    resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                      json={"vm_count": server.MAX_VM_COUNT})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert json.loads(configs.read_text())["ABCDE"]["vm_count"] == server.MAX_VM_COUNT


def test_update_pool_ignores_out_of_range_values_it_does_not_touch(
        tmp_path, monkeypatch):
    """A pre-existing out-of-range saved value must not block an unrelated
    update: only the overridden keys are range-checked."""
    with _portal(tmp_path, monkeypatch,
                 config_overrides={"vm_count": 10 ** 6}) as (client, _, _):
        monkeypatch.setattr(server, "template_check_error", lambda config: None)
        resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                          json={"pool_name": "Renamed"})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        # ...but overriding vm_count with another out-of-range value fails.
        resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                          json={"vm_count": 10 ** 6})
        assert resp.status_code == 400


def test_redeploy_rejects_count_out_of_range(portal):
    client, _, _ = portal
    for bad in (0, server.MAX_VM_COUNT + 1):
        resp = client.post("/api/admin/redeploy", headers=_auth(),
                           json={"code": "ABCDE", "count": bad})
        assert resp.status_code == 400, bad
        # The range check itself must fire, not a later template check.
        assert "count" in resp.get_json()["detail"]


def test_max_vm_count_constant_drives_the_routes(portal, monkeypatch):
    """The cap is read from the module constant at call time, so the env
    override (MAX_VM_COUNT) takes effect without a code change."""
    client, _, _ = portal
    monkeypatch.setattr(server, "MAX_VM_COUNT", 3)
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    assert client.put("/api/admin/pools/ABCDE", headers=_auth(),
                      json={"vm_count": 4}).status_code == 400
    assert client.put("/api/admin/pools/ABCDE", headers=_auth(),
                      json={"vm_count": 3}).status_code == 200
    assert client.post("/api/admin/provision", headers=_auth(),
                       json=_provision_body(vm_count=4)).status_code == 400
    assert client.post("/api/admin/redeploy", headers=_auth(),
                       json={"code": "ABCDE", "count": 4}).status_code == 400


def test_extend_hours_capped(portal):
    client, _, _ = portal
    assert client.post("/api/admin/extend", headers=_auth(),
                       json={"vmid": 301, "hours": 721}).status_code == 400
    assert client.post("/api/admin/extend", headers=_auth(),
                       json={"vmid": 301, "hours": 0}).status_code == 400
    resp = client.post("/api/admin/extend", headers=_auth(),
                       json={"vmid": 301, "hours": server.MAX_EXTEND_HOURS})
    assert resp.status_code == 200


def test_resume_clamps_explicit_paused_s(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch,
                 config_overrides={"paused_at": time.time() - 100}) \
            as (client, _, _):
        monkeypatch.setattr(server, "resume_worker", lambda *a, **kw: None)
        resp = client.post("/api/admin/pools/ABCDE/resume", headers=_auth(),
                           json={"paused_s": 10 ** 9})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["paused_s"] == server.PAUSED_S_MAX == 30 * 86400


def test_resume_clamps_computed_pause_credit(tmp_path, monkeypatch):
    """A pool paused 40 days computes a 40-day credit; it is clamped to 30
    days (clamped, not rejected, so the pool can still resume)."""
    with _portal(tmp_path, monkeypatch,
                 config_overrides={"paused_at": time.time() - 40 * 86400}) \
            as (client, _, _):
        monkeypatch.setattr(server, "resume_worker", lambda *a, **kw: None)
        resp = client.post("/api/admin/pools/ABCDE/resume", headers=_auth())
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["paused_s"] == server.PAUSED_S_MAX


def test_provision_rejects_ttl_out_of_range(portal):
    client, _, _ = portal
    for bad in (0, provision.GUAC_LINK_TTL_MIN - 1,
                provision.GUAC_LINK_TTL_MAX + 1):
        resp = client.post("/api/admin/provision", headers=_auth(),
                           json=_provision_body(guac_link_ttl_seconds=bad))
        assert resp.status_code == 400, bad
        assert "guac_link_ttl_seconds" in resp.get_json()["detail"]


def test_update_pool_rejects_ttl_override_out_of_range(portal, monkeypatch):
    client, _, _ = portal
    monkeypatch.setattr(server, "template_check_error", lambda config: None)
    for bad in (30, provision.GUAC_LINK_TTL_MAX + 1):
        resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                          json={"guac_link_ttl_seconds": bad})
        assert resp.status_code == 400, bad
    for good in (provision.GUAC_LINK_TTL_MIN, provision.GUAC_LINK_TTL_MAX):
        resp = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                          json={"guac_link_ttl_seconds": good})
        assert resp.status_code == 200, good


def test_entry_ttl_clamps_preexisting_config_values(portal):
    """Defense-in-depth: a pre-existing out-of-range guac_link_ttl_seconds
    in configs.json is clamped to the accepted range when read."""
    _, configs, _ = portal
    entry = {"pool_code": "ABCDE"}
    data = json.loads(configs.read_text())
    data["ABCDE"]["guac_link_ttl_seconds"] = 10
    configs.write_text(json.dumps(data))
    assert server.entry_ttl(entry) == provision.GUAC_LINK_TTL_MIN
    data["ABCDE"]["guac_link_ttl_seconds"] = 10 ** 9
    configs.write_text(json.dumps(data))
    assert server.entry_ttl(entry) == provision.GUAC_LINK_TTL_MAX
    data["ABCDE"]["guac_link_ttl_seconds"] = 7200
    configs.write_text(json.dumps(data))
    assert server.entry_ttl(entry) == 7200
    assert server.entry_ttl({"pool_code": "ZZZZZ"}) == server.DEFAULT_VM_TTL_SECONDS


# --- Item 9: redeploy rollback ----------------------------------------------

def test_redeploy_409_restores_previous_vm_count(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch,
                 config_overrides={"modified_at": 12345.0}) \
            as (client, configs, _):
        monkeypatch.setattr(server, "template_check_error", lambda config: None)
        monkeypatch.setattr(server, "start_job", lambda *a, **kw: None)
        resp = client.post("/api/admin/redeploy", headers=_auth(),
                           json={"code": "ABCDE", "count": 5})
        assert resp.status_code == 409
        saved = json.loads(configs.read_text())["ABCDE"]
        assert saved["vm_count"] == 2, "the new count must not stay saved"
        assert saved["modified_at"] == 12345.0


def test_redeploy_success_keeps_the_new_count(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch,
                 config_overrides={"modified_at": 12345.0}) \
            as (client, configs, _):
        monkeypatch.setattr(server, "template_check_error", lambda config: None)
        monkeypatch.setattr(provision, "run_parallel_provisioning",
                            lambda *a, **kw: [])
        resp = client.post("/api/admin/redeploy", headers=_auth(),
                           json={"code": "ABCDE", "count": 5})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert json.loads(configs.read_text())["ABCDE"]["vm_count"] == 5


# --- Item 10: prebind attach retry -------------------------------------------

def test_redeem_status_attach_failure_is_retried(portal, monkeypatch):
    client, _, pool = portal
    ticket = server.start_ticket(prebind={"code": "ABCD2345",
                                          "back_url": "", "done": False})
    server.set_ticket(ticket, status="ready", uid="u1")
    real_attach = server.attach_prebind
    calls = []

    def flaky_attach(uid, prebind):
        calls.append(uid)
        if len(calls) == 1:
            raise RuntimeError("pool store busy")
        return real_attach(uid, prebind)

    monkeypatch.setattr(server, "attach_prebind", flaky_attach)

    first = client.get(f"/api/redeem/{ticket}")
    assert first.status_code == 200
    assert calls == ["u1"]
    assert "prebind" not in first.get_json(), "the join code must not leak"
    # The flag was reset under the lock, so the next poll retries.
    assert server.redeem_tickets[ticket]["prebind_attached"] is False

    second = client.get(f"/api/redeem/{ticket}")
    assert second.status_code == 200
    assert calls == ["u1", "u1"]
    assert server.redeem_tickets[ticket]["prebind_attached"] is True
    stored = _entries(pool)[0]
    assert stored["prebind"]["code"] == "ABCD2345"


# --- Item 11: retryable replacement ------------------------------------------

def test_validate_replacement_failure_offers_retry(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch, entries=_expired_entries()) \
            as (client, _, pool):
        def boom(entry, ttl, **kw):
            raise RuntimeError("guac down")

        monkeypatch.setattr(provision, "mint_session_url", boom)
        resp = client.post("/api/validate", json={"uid": "gone"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["valid"] is False and body["expired"] is True
        assert body["retry"] is True
        assert "try again" in body["detail"].lower()
        entries = {e["vmid"]: e for e in _entries(pool)}
        # The old machine is claimed again but stays retired, so it never
        # re-circulates.
        assert entries[301]["claimed"] is True
        assert entries[301]["retired"] is True
        # The replacement's reservation was released.
        assert "reserved" not in entries[302]
        assert entries[302]["claimed"] is False


def test_validate_replacement_pruned_still_offers_retry(tmp_path, monkeypatch):
    """The replacement VM vanished externally: it is pruned, the old machine
    is restored to claimed, and the player can still retry."""
    with _portal(tmp_path, monkeypatch, entries=_expired_entries()) \
            as (client, _, pool):
        def gone(entry, ttl, **kw):
            raise provision.VMNotFoundError("no such vm")

        monkeypatch.setattr(provision, "mint_session_url", gone)
        body = client.post("/api/validate", json={"uid": "gone"}).get_json()
        assert body["retry"] is True
        entries = {e["vmid"]: e for e in _entries(pool)}
        assert 302 not in entries, "the dead replacement must be pruned"
        assert entries[301]["claimed"] is True
        assert entries[301]["retired"] is True


def test_validate_retry_then_succeeds(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch, entries=_expired_entries()) \
            as (client, _, pool):
        def boom(entry, ttl, **kw):
            raise RuntimeError("guac down")

        monkeypatch.setattr(provision, "mint_session_url", boom)
        assert client.post("/api/validate",
                           json={"uid": "gone"}).get_json()["retry"] is True
        monkeypatch.setattr(provision, "mint_session_url",
                            lambda entry, ttl, **kw: "https://guac.example/?token=new")
        body = client.post("/api/validate", json={"uid": "gone"}).get_json()
        assert body["url"] == "https://guac.example/?token=new"
        entries = {e["vmid"]: e for e in _entries(pool)}
        assert entries[302]["claimed"] is True
        assert entries[301]["retired"] is True
        assert entries[301]["claimed"] is False


# --- Item 12: bounded growth --------------------------------------------------

def test_stuck_ticket_older_than_24h_is_pruned(portal):
    client, _, _ = portal
    ticket = server.start_ticket()
    # Age the ticket past 24 h while it is still stuck in "provisioning"
    # (no ready/error status ever set a drop time for it).
    server.redeem_tickets[ticket]["created_at"] = time.time() - 90000
    assert client.get(f"/api/redeem/{ticket}").status_code == 404
    assert ticket not in server.redeem_tickets


def test_recent_stuck_ticket_survives_pruning(portal):
    client, _, _ = portal
    ticket = server.start_ticket()
    assert client.get(f"/api/redeem/{ticket}").status_code == 200
    assert ticket in server.redeem_tickets


def test_ticket_with_explicit_drop_time_uses_it(portal):
    """ticket_drop_at wins over created_at + 24 h when present."""
    ticket = server.start_ticket()
    server.set_ticket(ticket, status="ready", uid="u1")
    server.redeem_tickets[ticket]["created_at"] = time.time() - 90000
    server.prune_tickets_locked(time.time())
    assert ticket in server.redeem_tickets, "future drop time must keep it"
    server.ticket_drop_at[ticket] = time.time() - 1
    server.prune_tickets_locked(time.time())
    assert ticket not in server.redeem_tickets
    assert ticket not in server.ticket_drop_at


def test_job_log_default_cap_is_2000(portal):
    assert server.JOB_LOG_MAX_LINES == 2000
    job = {"log": []}
    for i in range(2005):
        server.job_log_append(job, f"m{i}")
    assert len(job["log"]) == 2000
    assert job["log"][0] == "m5"
    assert job["log"][-1] == "m2004"


def test_job_log_cap_applies_to_runner_appends(portal, monkeypatch):
    monkeypatch.setattr(server, "JOB_LOG_MAX_LINES", 5)

    def target(log):
        for i in range(10):
            log(f"line {i}")
        raise RuntimeError("boom")

    job = server.start_job("provision", target)
    deadline = time.time() + 5
    while time.time() < deadline and job["status"] == "running":
        time.sleep(0.01)
    assert job["status"] == "error"
    assert len(job["log"]) == 5
    assert job["log"][0] == "line 6"
    assert job["log"][-1] == "❌ Job failed: boom"


def test_poolstore_removes_stale_tmp_files(tmp_path):
    target = tmp_path / "pool.json"
    target.write_text("[]")
    stale = tmp_path / "pool.json.deadbeef.tmp"
    stale.write_text("partial write")
    old = time.time() - 2 * poolstore.STALE_TMP_SECONDS
    os.utime(stale, (old, old))
    fresh = tmp_path / "pool.json.cafebabe.tmp"
    fresh.write_text("recent partial write")
    other = tmp_path / "configs.json.deadbeef.tmp"
    other.write_text("another file's tmp")

    poolstore.update(target, lambda entries: entries + [{"vmid": 1}])

    assert not stale.exists(), "a stale tmp must be removed"
    assert fresh.exists(), "a young tmp must be kept"
    assert other.exists(), "another file's tmp must be kept"
    assert json.loads(target.read_text()) == [{"vmid": 1}]


# --- Item 13: setup.sh checkout verification ----------------------------------

CLONE_URL = "https://github.com/hnasheralneam/workshop-vm-distribution.git"


def _run_app_clone(tmp_path, origin, clone_url, with_origin=True):
    """Extract module_app_clone from deploy/setup.sh and run it in bash
    against a temp git checkout, like test_setup_env.py does."""
    app_dir = tmp_path / "app"
    checkout = app_dir / "workshop-vm-distribution"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    if with_origin:
        subprocess.run(["git", "remote", "add", "origin", origin],
                       cwd=checkout, check=True)
    wrapper = (
        f"APP_DIR={shlex.quote(str(app_dir))}\n"
        f"REPO_CLONE_URL={shlex.quote(clone_url)}\n"
        + _extract_function(SETUP_SH.read_text(encoding="utf-8"),
                            "module_app_clone")
        + "\nmodule_app_clone\n"
    )
    return subprocess.run(["bash", "-c", wrapper],
                          capture_output=True, text=True)


def test_module_app_clone_refuses_a_foreign_origin(tmp_path):
    result = _run_app_clone(tmp_path, "https://github.com/evil/fork.git",
                            CLONE_URL)
    assert result.returncode == 1
    assert "does not match" in result.stderr


def test_module_app_clone_accepts_the_matching_origin(tmp_path):
    result = _run_app_clone(tmp_path, CLONE_URL, CLONE_URL)
    assert result.returncode == 0, result.stderr


def test_module_app_clone_refuses_a_checkout_without_origin(tmp_path):
    result = _run_app_clone(tmp_path, None, CLONE_URL, with_origin=False)
    assert result.returncode == 1
    assert "origin" in result.stderr
