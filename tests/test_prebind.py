"""Offline tests for the prebind handoff.

No Proxmox or Guacamole calls: minting and guest exec are stubbed.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

import guest
import server


def _config(pool_file):
    return {
        "POOL1": {"pool_name": "Huitz Ranked", "pool_code": "POOL1",
                  "url_output_file": str(pool_file),
                  "template_vm_access_method": "ssh",
                  "template_vm_username": "u", "template_vm_password": "p",
                  "template_vm_id": 174, "dispenser": True, "private": True,
                  "vm_count": 1, "guac_link_ttl_seconds": 7200},
    }


def _entry(expires_in=3600):
    return {"vmid": 500, "student_id": "ranked-1", "uid": "u1",
            "url": "http://guac/original", "claimed": False,
            "expires_at": time.time() + expires_in, "access_method": "ssh",
            "pool_code": "POOL1", "template_vm_username": "u",
            "template_vm_password": "p", "created_at": time.time()}


class PrebindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.pool = self.tmp / "pool.json"
        configs = self.tmp / "configs.json"
        configs.write_text(json.dumps(_config(self.pool)))
        self.pool.write_text(json.dumps([_entry()]))
        self.patches = [
            mock.patch.object(server, "POOL_FILE", self.pool),
            mock.patch.object(server, "CONFIGS_FILE", configs),
            mock.patch.object(server, "PREBIND_SECRET", "sec"),
            mock.patch.object(server, "PREBIND_COMMAND", "/opt/join --code {code}"),
            mock.patch.object(server, "ADMIN_PASSWORD", "pw"),
            mock.patch.object(server, "PUBLIC_URL", "http://portal.example"),
            mock.patch.object(server.provision, "mint_session_url",
                              return_value="http://guac/fresh"),
        ]
        for patch in self.patches:
            patch.start()
        server.limiter.enabled = True
        server.limiter.reset()
        self.client = server.app.test_client()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def _claim(self, code="ABCD2345", secret="sec"):
        headers = {"X-Portal-Secret": secret} if secret is not None else {}
        return self.client.post("/api/claim", json={
            "code": "POOL1",
            "prebind": {"code": code, "back_url": "http://engine/back"},
        }, headers=headers)

    def test_claim_stores_prebind_and_returns_stable_open_link(self):
        response = self._claim()
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertEqual(body["open_url"], "http://portal.example/r/u1")
        stored = server.poolstore.load(self.pool)[0]
        self.assertEqual(stored["prebind"]["code"], "ABCD2345")
        self.assertFalse(stored["prebind"]["done"])

    def test_claim_with_wrong_secret_is_refused(self):
        self.assertEqual(self._claim(secret="nope").status_code, 403)
        self.assertNotIn("prebind", server.poolstore.load(self.pool)[0])

    def test_claim_is_refused_when_prebind_is_disabled(self):
        with mock.patch.object(server, "PREBIND_SECRET", ""):
            self.assertEqual(self._claim().status_code, 403)

    def test_open_joins_the_guest_once_then_reuses_the_result(self):
        self._claim()
        argv_seen = []
        status = {"exited": True, "exitcode": 0, "out-data": "joined\n"}
        with mock.patch.object(server.guest, "run",
                               side_effect=lambda px, node, vmid, argv, timeout_s:
                               argv_seen.append(argv) or status) as run, \
                mock.patch.object(server.destroy, "build_config",
                                  return_value={"proxmox_node": "proxmox"}), \
                mock.patch.object(server.destroy, "get_proxmox_client",
                                  return_value=object()):
            first = self.client.post("/api/open/u1")
            self.assertEqual(first.status_code, 200)
            self.assertTrue(first.get_json()["joined"])
            self.assertEqual(first.get_json()["url"], "http://guac/fresh")
            self.assertEqual(argv_seen[0][-2:], ["--code", "ABCD2345"])
            self.assertEqual(run.call_count, 1)
            second = self.client.post("/api/open/u1")
            self.assertTrue(second.get_json()["joined"])
            self.assertEqual(run.call_count, 1)
        stored = server.poolstore.load(self.pool)[0]
        self.assertTrue(stored["prebind"]["done"])

    def test_open_with_a_failing_join_still_returns_the_vm(self):
        self._claim()
        status = {"exited": True, "exitcode": 1,
                  "err-data": "join code expired"}
        with mock.patch.object(server.guest, "run", return_value=status), \
                mock.patch.object(server.destroy, "build_config",
                                  return_value={"proxmox_node": "proxmox"}), \
                mock.patch.object(server.destroy, "get_proxmox_client",
                                  return_value=object()):
            body = self.client.post("/api/open/u1").get_json()
        self.assertTrue(body["valid"])
        self.assertFalse(body["joined"])
        self.assertIn("join code expired", body["detail"])
        self.assertEqual(body["back_url"], "http://engine/back")
        self.assertFalse(server.poolstore.load(self.pool)[0]["prebind"]["done"])

    def test_open_does_not_extend_the_machine_lifetime(self):
        self._claim()
        before = server.poolstore.load(self.pool)[0]["expires_at"]
        with mock.patch.object(server.guest, "run",
                               return_value={"exited": True, "exitcode": 0}), \
                mock.patch.object(server.destroy, "build_config",
                                  return_value={"proxmox_node": "proxmox"}), \
                mock.patch.object(server.destroy, "get_proxmox_client",
                                  return_value=object()):
            self.client.post("/api/open/u1")
        stored = server.poolstore.load(self.pool)[0]
        self.assertEqual(stored["expires_at"], before)
        self.assertEqual(stored["url"], "http://guac/fresh")

    def test_expired_machine_points_back_to_the_competition(self):
        self._claim()
        entries = server.poolstore.load(self.pool)
        entries[0]["expires_at"] = time.time() - 1
        self.pool.write_text(json.dumps(entries))
        body = self.client.post("/api/open/u1").get_json()
        self.assertFalse(body["valid"])
        self.assertTrue(body["expired"])
        self.assertEqual(body["back_url"], "http://engine/back")

    def test_prebind_rotation_is_ignored_after_the_box_joined(self):
        self._claim()
        server.poolstore.update(self.pool, lambda entries: [
            {**e, "prebind": {**e["prebind"], "done": True}} for e in entries])
        response = self.client.post("/api/prebind", json={
            "uid": "u1", "code": "ZZZZ9999"},
            headers={"X-Portal-Secret": "sec"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("ignored", response.get_json())

    def test_redeem_never_leaks_the_join_code_and_attaches_it(self):
        ticket = server.start_ticket(prebind={"code": "ABCD2345",
                                              "back_url": "http://engine/back",
                                              "done": False})
        server.set_ticket(ticket, status="ready", uid="u1")
        body = self.client.get(f"/api/redeem/{ticket}").get_json()
        self.assertNotIn("prebind", body)
        self.assertEqual(body["open_url"], "http://portal.example/r/u1")
        # The code moved onto the machine, ready for the first open.
        stored = server.poolstore.load(self.pool)[0]
        self.assertEqual(stored["prebind"]["code"], "ABCD2345")

    def test_engine_claims_are_exempt_from_the_browser_rate_limit(self):
        # A class joining at once makes the engine claim from one IP; the
        # 10/minute browser limit must not throttle a shared-secret caller.
        entries = []
        for i in range(12):
            entry = _entry()
            entry["vmid"] = 600 + i
            entry["uid"] = f"u{i}"
            entries.append(entry)
        self.pool.write_text(json.dumps(entries))
        for _ in range(12):
            self.assertEqual(self._claim().status_code, 200)

    def _open(self, status, uid="u1"):
        with mock.patch.object(server.guest, "run", return_value=status), \
                mock.patch.object(server.destroy, "build_config",
                                  return_value={"proxmox_node": "proxmox"}), \
                mock.patch.object(server.destroy, "get_proxmox_client",
                                  return_value=object()):
            return self.client.post(f"/api/open/{uid}")

    def test_windows_command_keeps_its_backslashes(self):
        template = r'python "C:\Program Files\agent.pyz" --code {code}'
        with mock.patch.object(server, "PREBIND_COMMAND_WINDOWS", template):
            argv = server.prebind_argv({"access_method": "rdp"}, "ABCD2345")
        self.assertEqual(argv, ["python", r"C:\Program Files\agent.pyz",
                                "--code", "ABCD2345"])
        self.assertEqual(server.prebind_argv({"access_method": "ssh"}, "ABCD2345"),
                         ["/opt/join", "--code", "ABCD2345"])

    def test_malformed_command_still_offers_the_vm(self):
        self._claim()
        with mock.patch.object(server, "PREBIND_COMMAND", 'join "{code}'):
            body = self._open({}).get_json()
        self.assertTrue(body["valid"])
        self.assertFalse(body["joined"])
        self.assertIn("malformed", body["detail"])

    def test_join_killed_by_a_signal_is_not_a_success(self):
        self._claim()
        body = self._open({"exited": 1, "signal": 9}).get_json()
        self.assertFalse(body["joined"])
        self.assertIn("signal 9", body["detail"])
        self.assertFalse(server.poolstore.load(self.pool)[0]["prebind"]["done"])

    def test_released_machine_points_back_to_the_competition(self):
        self._claim()
        server.poolstore.update(self.pool, lambda entries: [
            {**e, "released": True, "expires_at": time.time()} for e in entries])
        response = self.client.post("/api/open/u1")
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["back_url"], "http://engine/back")

    def test_a_classroom_can_open_links_from_one_address(self):
        entries = [{**_entry(), "vmid": 600 + i, "uid": f"u{i}", "claimed": True}
                   for i in range(40)]
        self.pool.write_text(json.dumps(entries))
        codes = {self._open({}, f"u{i}").status_code for i in range(40)}
        self.assertEqual(codes, {200})
        codes = [self._open({}, "u0").status_code for _ in range(30)]
        self.assertEqual(codes[-1], 429)

    def test_back_url_must_be_a_web_address(self):
        for bad in ("javascript:alert(1)", "data:text/html,x", None):
            self.assertEqual(server.clean_back_url(bad), "")
        self.assertEqual(server.clean_back_url("https://e/x"), "https://e/x")

    def test_used_vm_is_never_handed_out_after_a_renewal(self):
        self._claim()
        server.poolstore.update(self.pool, lambda entries: [
            {**e, "expires_at": time.time() - 5} for e in entries])
        self.client.post("/api/validate", json={"uid": "u1"})
        renewed = self.client.post("/api/admin/lease", auth=("admin", "pw"),
                                   json={"pool_code": "POOL1", "seconds": 1800})
        self.assertEqual(renewed.get_json()["renewed"], 0)
        extended = self.client.post("/api/admin/extend", auth=("admin", "pw"),
                                    json={"vmid": 500, "hours": 1})
        self.assertEqual(extended.status_code, 404)
        entry = server.poolstore.load(self.pool)[0]
        self.assertFalse(server.is_available({**entry, "expires_at": time.time() + 9999}))

    def test_open_page_is_served_for_the_uid(self):
        page = self.client.get("/r/u1").get_data(as_text=True)
        self.assertIn('/api/open/', page)
        self.assertIn('"u1"', page)


class GuestExecTests(unittest.TestCase):
    def _run(self, *outcomes):
        """Run against an agent whose exec calls yield these outcomes in turn."""
        proxmox, agents = mock.MagicMock(), {}
        proxmox.nodes.return_value.qemu.return_value.agent.side_effect = (
            lambda name: agents.setdefault(name, mock.MagicMock()))
        agents["exec"] = mock.MagicMock()
        agents["exec"].post.side_effect = outcomes
        agents["exec-status"] = mock.MagicMock()
        agents["exec-status"].get.return_value = {"exited": 1, "exitcode": 0}
        result = None
        with mock.patch.object(guest.time, "sleep"):
            try:
                result = guest.run(proxmox, "n", 1, ["join"])
            except guest.GuestError:
                pass
        return result, agents["exec"].post.call_count

    def test_lost_reply_never_runs_the_command_twice(self):
        for error in (requests.exceptions.ReadTimeout("lost"),
                      requests.exceptions.ConnectionError("reset")):
            self.assertEqual(self._run(error, {"pid": 1}), (None, 1))

    def test_command_that_never_started_is_retried_once(self):
        error = RuntimeError("500 QEMU guest agent is not running")
        result, calls = self._run(error, {"pid": 1})
        self.assertEqual((result["exitcode"], calls), (0, 2))


if __name__ == "__main__":
    unittest.main()
