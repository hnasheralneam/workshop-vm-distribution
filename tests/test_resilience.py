"""Slow VMs, restarts and busy jobs must not take the portal down with them."""
import json
import shlex
import subprocess
import threading
import time

import pytest

import destroy
import provision
import server
from test_setup_env import SETUP_SH, _extract_function


def _entry(vmid, **fields):
    return {"vmid": vmid, "uid": f"u{vmid}", "student_id": f"p-{vmid}", "url": "x",
            "claimed": True, "pool_code": "ABCDE", "access_method": "ssh",
            "expires_at": time.time() + 3600, "created_at": time.time(), **fields}


@pytest.fixture
def portal(tmp_path, monkeypatch):
    (tmp_path / "configs.json").write_text(json.dumps(
        {"ABCDE": {"pool_name": "P", "pool_code": "ABCDE"}}))
    monkeypatch.setattr(server, "CONFIGS_FILE", tmp_path / "configs.json")
    monkeypatch.setattr(server, "POOL_FILE", tmp_path / "pool.json")
    monkeypatch.setattr(server.limiter, "enabled", False)
    monkeypatch.setattr(server, "OPEN_WAIT_SECONDS", 0.05)

    def set_pool(*entries):
        (tmp_path / "pool.json").write_text(json.dumps(list(entries)))
    set_pool(_entry(1))
    return server.app.test_client(), set_pool, tmp_path / "pool.json"


def _poll(client, uid, job):
    for _ in range(200):
        response = client.post(f"/api/open/{uid}?poll=1&job={job}")
        if response.status_code != 202:
            return response
        time.sleep(0.01)
    raise AssertionError("open never finished")


# --- a slow VM does not hold web requests ---------------------------------

def test_slow_open_returns_at_once_and_runs_only_once(portal, monkeypatch):
    client, _, _ = portal
    release, calls = threading.Event(), []
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda *a, **k: (calls.append(1), release.wait(5), "http://g")[2])
    began = time.time()
    replies = [client.post("/api/open/u1?poll=1") for _ in range(40)]
    assert time.time() - began < 2
    assert {r.status_code for r in replies} == {202}
    jobs = {r.get_json()["job"] for r in replies}
    assert len(jobs) == 1
    release.set()
    done = _poll(client, "u1", jobs.pop())
    assert done.status_code == 200 and done.get_json()["url"] == "http://g"
    assert len(calls) == 1


def test_plain_open_gets_one_complete_answer(portal, monkeypatch):
    """A scoring engine calls once and does not poll."""
    client, _, _ = portal
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda *a, **k: (time.sleep(0.3), "http://g")[1])
    reply = client.post("/api/open/u1")
    assert reply.status_code == 200 and reply.get_json()["url"] == "http://g"


def test_plain_opens_cannot_hold_every_thread(portal, monkeypatch):
    client, _, _ = portal
    release = threading.Event()
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda *a, **k: (release.wait(5), "http://g")[1])
    monkeypatch.setattr(server, "_open_waiters", threading.BoundedSemaphore(1))
    assert server._open_waiters.acquire(blocking=False)
    began = time.time()
    reply = client.post("/api/open/u1")
    assert reply.status_code == 503 and time.time() - began < 1
    server._open_waiters.release()
    release.set()
    assert client.post("/api/open/u1").status_code == 200


def test_open_result_is_only_for_its_own_vm(portal, monkeypatch):
    client, set_pool, _ = portal
    set_pool(_entry(1), _entry(2))
    release = threading.Event()
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda entry, *a, **k: (release.wait(5), f"http://{entry['uid']}")[1])
    job = client.post("/api/open/u1?poll=1").get_json()["job"]
    release.set()
    _poll(client, "u1", job)
    assert client.post(f"/api/open/u2?poll=1&job={job}").get_json().get("url") != "http://u1"


def test_release_during_a_slow_open_wins(portal, monkeypatch):
    client, set_pool, _ = portal
    release = threading.Event()
    monkeypatch.setattr(provision, "mint_session_url",
                        lambda *a, **k: (release.wait(5), "http://g")[1])
    job = client.post("/api/open/u1?poll=1").get_json()["job"]
    set_pool(_entry(1, released=True))
    release.set()
    assert _poll(client, "u1", job).status_code == 410


def test_web_requests_wait_only_briefly_for_an_address(portal, monkeypatch):
    client, _, _ = portal
    waits = []

    def mint(entry, ttl, log=None, ip_timeout=None):
        waits.append(ip_timeout)
        raise RuntimeError("no address")
    monkeypatch.setattr(provision, "mint_session_url", mint)
    client.post("/api/validate", json={"uid": "u1"})
    client.post("/api/reconnect", json={"uid": "u1"})
    assert waits == [server.REQUEST_IP_TIMEOUT] * 2


# --- builds cut off by a restart ------------------------------------------

class _Proxmox:
    """Just enough of the API to read one VM's config."""
    def __init__(self, vms):
        self.vms = vms

    def nodes(self, _):
        return self

    def qemu(self, vmid):
        self.vmid = vmid
        return self

    @property
    def config(self):
        return self

    def get(self):
        if self.vmid not in self.vms:
            exc = RuntimeError("Configuration file does not exist")
            exc.status_code = 500
            raise exc
        return self.vms[self.vmid]


@pytest.fixture
def builds(portal, monkeypatch):
    destroyed = []
    vms = {}
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda c: _Proxmox(vms))
    monkeypatch.setattr(destroy, "destroy_worker",
                        lambda px, node, vmid, name, log: destroyed.append(vmid))

    def record(vmid, owner="1:0:gone", age=0):
        provision.poolstore.update(provision.BUILDING_FILE, lambda rs: rs + [
            {"vmid": vmid, "name": f"workshop-p-{vmid}", "owner": owner,
             "created_at": time.time() - age}])
    return vms, destroyed, record


def _recorded():
    return [r["vmid"] for r in provision.poolstore.load(provision.BUILDING_FILE)]


def test_interrupted_build_is_destroyed(builds):
    vms, destroyed, record = builds
    vms[50] = {"name": "workshop-p-50"}
    record(50)
    server.clean_abandoned_builds()
    assert destroyed == [50] and _recorded() == []


def test_build_in_progress_is_left_alone(builds):
    vms, destroyed, _ = builds
    vms[50] = {"name": "workshop-p-50"}
    provision.begin_build(50, "workshop-p-50")
    server.clean_abandoned_builds()
    assert destroyed == [] and _recorded() == [50]


@pytest.mark.parametrize("vmid, vm, age, kept", [
    (50, {"name": "someone-elses-vm"}, 0, []),       # id reused: never touch it
    (1, {"name": "workshop-p-1"}, 0, []),            # finished: it is in the pool
    (50, {"lock": "clone"}, 0, [50]),                # still cloning: next time
    (50, None, 0, [50]),                             # clone request in flight
    (50, None, 999, []),                             # never came to exist
])
def test_records_that_must_not_destroy_anything(builds, vmid, vm, age, kept):
    vms, destroyed, record = builds
    if vm:
        vms[vmid] = vm
    record(vmid, age=age)
    server.clean_abandoned_builds()
    assert destroyed == [] and _recorded() == kept


def test_failed_cleanup_is_retried(builds, monkeypatch):
    vms, destroyed, _ = builds
    vms[50] = {"name": "workshop-p-50"}
    provision.begin_build(50, "workshop-p-50")
    provision.abandon_build(50)
    server.clean_abandoned_builds()
    assert destroyed == [50]


# --- cleanup alongside admin jobs -----------------------------------------

def test_reaper_works_while_an_admin_job_runs(portal, monkeypatch):
    _, set_pool, _ = portal
    set_pool(_entry(1, expires_at=time.time() - 5))
    monkeypatch.setattr(server, "jobs", {"provision": {"status": "running"}})
    modes = []
    monkeypatch.setattr(destroy, "run_teardown", lambda c, mode, **k: modes.append(mode) or [])
    monkeypatch.setattr(server, "sweep_ghost_vms", lambda: None)
    naps = []

    def nap(_):
        naps.append(1)
        if len(naps) > 1:
            raise SystemExit
    monkeypatch.setattr(server.time, "sleep", nap)
    with pytest.raises(SystemExit):
        server.reap_expired_vms()
    assert modes == ["expired"]


def test_admin_destroy_and_reaper_never_take_the_same_vm(portal, monkeypatch):
    _, set_pool, pool = portal
    set_pool(_entry(1, expires_at=time.time() - 5), _entry(2, expires_at=time.time() - 5))
    monkeypatch.setattr(destroy, "get_proxmox_client", lambda c: None)
    monkeypatch.setattr(destroy, "list_workshop_vms", lambda p, n: [
        {"vmid": v, "name": f"workshop-p-{v}"} for v in (1, 2)])
    destroyed = []
    config = {"url_output_file": str(pool), "proxmox_node": "pve"}

    def worker(px, node, vmid, name, log):
        destroyed.append(vmid)
        if vmid == 1 and destroyed.count(1) == 1:
            destroy.run_teardown(config, mode="expired", log=lambda m: None)
        return "ok"
    monkeypatch.setattr(destroy, "destroy_worker", worker)
    destroy.run_teardown(config, mode="specific", vmids=[1], log=lambda m: None)
    assert sorted(destroyed) == [1, 2]
    assert json.loads(pool.read_text()) == []


# --- installer rerun ------------------------------------------------------

def test_setup_rerun_accepts_a_checkout_owned_by_the_service_user(tmp_path):
    """setup.sh runs as root on a checkout it gave to another user."""
    script = f"""set -euo pipefail
APP_DIR={shlex.quote(str(tmp_path))} REPO_CLONE_URL=https://example.invalid/r.git
git init -q "$APP_DIR/workshop-vm-distribution"
git -C "$APP_DIR/workshop-vm-distribution" remote add origin "$REPO_CLONE_URL"
export GIT_TEST_ASSUME_DIFFERENT_OWNER=1
{_extract_function(SETUP_SH.read_text(encoding="utf-8"), "module_app_clone")}
module_app_clone
"""
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
