"""Pool pause/resume against a fake Proxmox, no network."""
import base64
import json
import time

import pytest

import destroy
import provision
import server


class _Action:
    def __init__(self, vm, target):
        self.vm = vm
        self.target = target

    def post(self, **kwargs):
        self.vm.state = self.target
        return "upid"


class _Current:
    def __init__(self, vm):
        self.vm = vm

    def get(self):
        return {"status": self.vm.state}


class _Status:
    def __init__(self, vm):
        self.vm = vm

    @property
    def current(self):
        return _Current(self.vm)

    @property
    def suspend(self):
        return _Action(self.vm, "stopped")

    @property
    def stop(self):
        return _Action(self.vm, "stopped")

    @property
    def resume(self):
        return _Action(self.vm, "running")

    @property
    def start(self):
        return _Action(self.vm, "running")


class _VM:
    def __init__(self, state="running"):
        self.state = state

    @property
    def status(self):
        return _Status(self)


class _Node:
    def __init__(self, vms):
        self.vms = vms

    def qemu(self, vmid):
        return self.vms[vmid]


class _Proxmox:
    def __init__(self, vms):
        self._node = _Node(vms)

    def nodes(self, name):
        return self._node


@pytest.fixture()
def portal(tmp_path, monkeypatch):
    configs = tmp_path / "configs.json"
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps([
        {"vmid": 201, "student_id": "pause-1", "uid": "u1", "claimed": True,
         "pool_code": "ABCDE", "expires_at": time.time() + 3600},
        {"vmid": 202, "student_id": "pause-2", "uid": "u2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": time.time() + 3600},
    ]))
    configs.write_text(json.dumps({
        "ABCDE": {
            "pool_name": "Pause Test", "pool_code": "ABCDE",
            "template_vm_id": 100, "template_vm_access_method": "ssh",
            "template_vm_username": "u", "template_vm_password": "p",
            "vm_count": 2, "dispenser": True, "private": True,
            "guac_link_ttl_seconds": 7200, "proxmox_node": "pve",
            "url_output_file": str(pool),
        }
    }))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
    # The fixture pool is private: claims come from the engine, which
    # identifies itself with the shared secret.
    monkeypatch.setattr(server, "PREBIND_SECRET", "sec")
    monkeypatch.setattr(server, "jobs",
                        {"provision": None, "destroy": None,
                         "pause": None, "resume": None})
    vms = {201: _VM(), 202: _VM()}
    monkeypatch.setattr(provision, "get_proxmox_client",
                        lambda config: _Proxmox(vms))
    monkeypatch.setattr(provision, "wait_for_task", lambda *a, **k: None)
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, ttl: "https://guac.example/?token=t")
    server.limiter.enabled = False
    server.app.config["TESTING"] = True
    with server.app.test_client() as client:
        yield client, configs, pool, vms


def _auth():
    return {"Authorization": "Basic "
            + base64.b64encode(b"admin:pw").decode()}


def _wait_job(client, job_id):
    deadline = time.time() + 5
    while time.time() < deadline:
        row = client.get(f"/api/admin/job/{job_id}", headers=_auth()).get_json()
        if row.get("status") in ("done", "error"):
            return row
        time.sleep(0.02)
    raise AssertionError("portal job did not finish")


def test_pause_then_resume_end_to_end(portal):
    client, configs, pool, vms = portal
    start = time.time()
    resp = client.post("/api/admin/pools/ABCDE/pause", headers=_auth(),
                       json={"mode": "suspend", "todisk": True,
                             "paused_at": start})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    job = _wait_job(client, body["job_id"])
    assert job["status"] == "done", job
    cfg = json.loads(configs.read_text())["ABCDE"]
    assert cfg["paused_at"] == pytest.approx(start, abs=1)
    assert cfg["pause_state"] == "paused"
    assert vms[201].state == "stopped" and vms[202].state == "stopped"
    entries = json.loads(pool.read_text())
    assert all(e.get("paused") for e in entries)

    # New claims/opens are refused while paused. The claim is an engine call
    # (private pool) and carries the shared secret.
    assert client.post("/api/claim", json={"code": "ABCDE"},
                       headers={"X-Portal-Secret": "sec"}).status_code == 423
    assert client.post("/api/open/u1").status_code == 423
    assert client.post("/api/validate", json={"uid": "u1"}).status_code == 423

    # Resume restores the VMs and extends the claim expiry.
    resp = client.post("/api/admin/pools/ABCDE/resume", headers=_auth(),
                       json={"paused_s": 300})
    assert resp.status_code == 200
    job = _wait_job(client, resp.get_json()["job_id"])
    assert job["status"] == "done", job
    cfg = json.loads(configs.read_text())["ABCDE"]
    assert cfg["paused_at"] is None and cfg["pause_state"] == "none"
    assert vms[201].state == "running" and vms[202].state == "running"
    entries = json.loads(pool.read_text())
    assert not any(e.get("paused") for e in entries)
    assert all(e["expires_at"] > time.time() + 3000 for e in entries)
    assert client.post("/api/validate", json={"uid": "u1"}).status_code == 200


def test_pause_is_idempotent_and_blocks_admin_redeploy(portal):
    client, configs, pool, vms = portal
    first = client.post("/api/admin/pools/ABCDE/pause", headers=_auth(),
                        json={"mode": "suspend", "paused_at": time.time()})
    assert first.status_code == 200
    _wait_job(client, first.get_json()["job_id"])
    second = client.post("/api/admin/pools/ABCDE/pause", headers=_auth(),
                         json={"mode": "suspend"})
    assert second.status_code == 200
    _wait_job(client, second.get_json()["job_id"])
    assert client.post("/api/admin/redeploy", headers=_auth(),
                       json={"code": "ABCDE", "count": 1}).status_code == 423
    assert client.put("/api/admin/pools/ABCDE", headers=_auth(),
                      json={"pool_name": "Changed"}).status_code == 423
    # Not paused again -> the resume is a no-op success.
    third = client.post("/api/admin/pools/ABCDE/resume", headers=_auth())
    assert third.status_code == 200
    _wait_job(client, third.get_json()["job_id"])
    fourth = client.post("/api/admin/pools/ABCDE/resume", headers=_auth())
    assert fourth.status_code == 200
    assert fourth.get_json()["already"] is True



def test_expired_teardown_skips_paused_pool(tmp_path, monkeypatch):
    """The reaper must not destroy a paused pool's VMs (no-penalty pause)."""
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps([
        {"vmid": 201, "name": "workshop-paused", "pool_code": "ABCDE",
         "expires_at": time.time() - 60},
        {"vmid": 202, "name": "workshop-live", "pool_code": "ZZZZZ",
         "expires_at": time.time() - 60},
    ]))
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda config: object())
    monkeypatch.setattr(destroy, "list_workshop_vms",
                        lambda proxmox, node: [
                            {"vmid": 201, "name": "workshop-paused"},
                            {"vmid": 202, "name": "workshop-live"},
                        ])
    destroyed = []

    def fake_destroy(proxmox, node, vmid, name, log):
        destroyed.append(vmid)
        return f"destroyed {vmid}"

    monkeypatch.setattr(destroy, "destroy_worker", fake_destroy)
    config = {"url_output_file": str(pool), "proxmox_node": "pve"}
    try:
        destroy.run_teardown(config, mode="expired",
                             skip_pool_codes={"ABCDE"})
    except Exception:
        pass
    assert destroyed == [202], destroyed
