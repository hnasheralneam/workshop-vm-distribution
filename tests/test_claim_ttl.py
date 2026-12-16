"""Claim TTL vs. run length.

A pool's ``guac_link_ttl_seconds`` is the clock the reaper judges every VM by,
claimed ones included — the Dec-12 tryout lost a bound box (VM 1038) at 2h
while its run clock had an hour left. The pool config stays the floor; the
caller that knows the run length (the scoring engine, at bind) may raise a
claim's clock, and the entry remembers that so later mints match it.
"""
import base64
import contextlib
import json
import time

import pytest

import destroy
import provision
import server

RUN_TTL = 3 * 3600 + 2100  # a 3h tryout: duration + release grace + slack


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
        {"vmid": 301, "student_id": "tryout-1", "claimed": False,
         "pool_code": "ABCDE", "expires_at": time.time() + pool_ttl,
         "created_at": time.time()},
        {"vmid": 302, "student_id": "tryout-2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": time.time() + pool_ttl,
         "created_at": time.time()},
    ]))
    monkeypatch.setattr(server, "CONFIGS_FILE", configs)
    monkeypatch.setattr(server, "POOL_FILE", pool)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "pw")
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
    resp = client.post("/api/claim", json={"code": "ABCDE", **body})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def test_claim_honours_a_longer_run_than_the_pool_clock(tmp_path, monkeypatch):
    """The bug: a 3h run on a 2h pool. The hint must win — a bound box lives at
    least as long as the run it is bound to."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        before = time.time()
        body = _claim(client, min_ttl_seconds=RUN_TTL)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["expires_at"] >= before + RUN_TTL
        assert body["expires_at"] == pytest.approx(entry["expires_at"])
        assert minted == [RUN_TTL], "the session must outlive the run too"
        assert entry["claim_ttl_seconds"] == RUN_TTL


def test_claim_without_a_hint_keeps_the_pool_default(tmp_path, monkeypatch):
    """Backward compatibility: nothing sent, nothing changed."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        _claim(client)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert minted == [7200]
        assert entry["expires_at"] <= time.time() + 7200
        assert entry["claim_ttl_seconds"] == 7200


def test_hint_never_shortens_what_the_operator_set(tmp_path, monkeypatch):
    """A pool configured for 4h is a floor, not a ceiling to be undercut."""
    with _portal(tmp_path, monkeypatch,
                 pool_ttl=14400) as (client, _c, pool, minted):
        _claim(client, min_ttl_seconds=600)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert minted == [14400]
        assert entry["expires_at"] >= time.time() + 14400 - 5


def test_hint_is_capped_and_junk_ignored(tmp_path, monkeypatch):
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, _minted):
        body = _claim(client, min_ttl_seconds=10 ** 12)
        assert body["expires_at"] <= time.time() + server.CLAIM_TTL_MAX_SECONDS
        for junk in ("7200", True, 0, -5, None, 1.5):
            pool.write_text(json.dumps([
                {"vmid": 301, "student_id": "tryout-1", "claimed": False,
                 "pool_code": "ABCDE", "expires_at": time.time() + 7200}]))
            body = _claim(client, min_ttl_seconds=junk)
            assert body["expires_at"] == pytest.approx(time.time() + 7200, abs=10)


def test_reopening_a_bound_box_keeps_its_claim_clock(tmp_path, monkeypatch):
    """Every reopen mints a session for the claim's whole life, and reopening
    must not stretch the machine's own expiry."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        body = _claim(client, min_ttl_seconds=RUN_TTL)
        uid = body["uid"]
        minted.clear()
        deadline = next(e["expires_at"] for e in _entries(pool)
                        if e.get("claimed"))
        assert client.post(f"/api/open/{uid}").get_json()["valid"] is True
        assert minted == [RUN_TTL]
        assert next(e["expires_at"] for e in _entries(pool)
                    if e.get("claimed")) == deadline


def test_replacement_box_inherits_the_runs_clock(tmp_path, monkeypatch):
    """A box that dies mid-run is replaced for the same run, so the replacement
    gets the same TTL rather than the pool's default."""
    now = time.time()
    entries = [
        {"vmid": 301, "student_id": "tryout-1", "uid": "gone", "claimed": True,
         "pool_code": "ABCDE", "expires_at": now - 10,
         "claim_ttl_seconds": RUN_TTL, "url": "https://guac.example/?token=old"},
        {"vmid": 302, "student_id": "tryout-2", "claimed": False,
         "pool_code": "ABCDE", "expires_at": now + 7200},
    ]
    with _portal(tmp_path, monkeypatch,
                 entries=entries) as (client, _c, pool, minted):
        body = client.post("/api/validate", json={"uid": "gone"}).get_json()
        assert body["valid"] is False and body["expired"] is True
        replacement = next(e for e in _entries(pool) if e["vmid"] == 302)
        assert minted == [RUN_TTL]
        assert replacement["expires_at"] >= now + RUN_TTL


def test_reaper_spares_a_bound_box_until_the_run_ends(tmp_path, monkeypatch):
    """The destroy side: a claimed VM is only ever picked once its (run-aware)
    clock has actually lapsed."""
    now = time.time()
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps([
        # Bound two hours ago by a 3h claim: an hour of run left, must survive.
        {"vmid": 1038, "student_id": "tryout-1", "claimed": True,
         "pool_code": "ABCDE", "expires_at": now + 3600},
        # Same run, clock already past: fair game.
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


def test_an_extended_claim_keeps_its_mint_clock(tmp_path, monkeypatch):
    """A bump moves the box's clock and the clock every session is minted on,
    so an extended run does not lose its link at the old TTL."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, minted):
        body = _claim(client, min_ttl_seconds=7200)
        vmid = next(e["vmid"] for e in _entries(pool) if e.get("claimed"))
        minted.clear()
        assert client.post("/api/admin/extend", headers=_auth(),
                           json={"vmid": vmid, "hours": 3}).status_code == 200
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert entry["claim_ttl_seconds"] == 3 * 3600
        assert client.post(f"/api/open/{body['uid']}").get_json()["valid"] is True
        assert minted == [3 * 3600]


def test_bound_claim_is_not_expired_mid_run(tmp_path, monkeypatch):
    """The portal's own expiry predicate on the Dec-12 shape: bound with a
    run-aware clock, an hour of run still on it."""
    with _portal(tmp_path, monkeypatch) as (client, _c, pool, _minted):
        _claim(client, min_ttl_seconds=RUN_TTL)
        entry = next(e for e in _entries(pool) if e.get("claimed"))
        assert server.is_expired(entry) is False
        assert server.is_available(entry) is False  # bound, not up for grabs


def test_a_pool_clock_can_be_raised_without_reshorting_it(tmp_path, monkeypatch):
    """The live-environment repair for an existing pool: one admin call lifts a
    2h clock to cover a 3h run. A smaller request never undercuts what an
    operator already set."""
    with _portal(tmp_path, monkeypatch) as (client, configs, pool, _minted):
        # The PUT re-validates the template against Proxmox; stay hermetic.
        monkeypatch.setattr(server, "template_check_error", lambda config: None)
        out = client.put("/api/admin/pools/ABCDE", headers=_auth(),
                         json={"min_ttl_seconds": RUN_TTL})
        assert out.status_code == 200, out.get_data(as_text=True)
        cfg = json.loads(configs.read_text())["ABCDE"]
        assert cfg["guac_link_ttl_seconds"] == RUN_TTL
        # Everything else in the config is left alone.
        assert cfg["template_vm_id"] == 100 and cfg["dispenser"] is True
        assert "min_ttl_seconds" not in cfg
        client.put("/api/admin/pools/ABCDE", headers=_auth(),
                   json={"min_ttl_seconds": 60})
        assert json.loads(configs.read_text())["ABCDE"]["guac_link_ttl_seconds"] == RUN_TTL
