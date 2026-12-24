"""Wave-4c regressions (branch fix/wave1-bug-hunt): the prebind 502-then-403
join bug, portal side (fix A).

The portal ran the in-guest join command with a 90 s guest-exec budget while
the agent join's own worst case (huitz agent/join.py: up to 6 POST attempts
at 15 s each with backoff, three schtasks calls at 20 s each, a 2 s settle
and the 25 s first-checkin wait -- about 200 s) is far longer. On a slow
fresh clone the window expired after the engine had already bound the box,
the portal recorded prebind.error and reported joined:False, and the retry
re-presented the spent code. The window is now PREBIND_JOIN_TIMEOUT_S =
240 s, sized to that worst case with margin and still bounded (the open job
holds a portal thread), and the engine's console-open budget (huitz
engine/workshop.py OPEN_TOTAL_WAIT_S = 420 s) covers wait_ready's 120 s boot
wait + this window + a mint margin with headroom.

All offline: Proxmox/guest-agent calls are stubbed.
"""
import inspect

import guest
import server


def test_run_prebind_join_uses_the_coherent_window(monkeypatch):
    """run_prebind_join must hand the sized window to the guest exec, not a
    hardcoded value that can drift from the constant."""
    seen = {}

    def fake_run(proxmox, node, vmid, argv, timeout_s):
        seen["timeout_s"] = timeout_s
        seen["argv"] = argv
        return {"exited": True, "exitcode": 0, "out-data": "joined\n"}

    monkeypatch.setattr(server.guest, "run", fake_run)
    monkeypatch.setattr(server.destroy, "build_config",
                        lambda: {"proxmox_node": "pve"})
    monkeypatch.setattr(server.destroy, "get_proxmox_client",
                        lambda config: object())
    monkeypatch.setattr(server, "update_prebind", lambda uid, **fields: None)
    monkeypatch.setattr(server, "PREBIND_COMMAND", "/opt/join --code {code}")
    entry = {"uid": "u1", "vmid": 500, "access_method": "ssh"}
    ok, detail = server.run_prebind_join(entry, {"code": "ABCD2345"})
    assert ok is True and detail is None
    assert seen["timeout_s"] == server.PREBIND_JOIN_TIMEOUT_S
    assert seen["argv"] == ["/opt/join", "--code", "ABCD2345"]


def test_prebind_window_covers_the_agent_join_worst_case():
    """The window must fit the agent join's worst case (huitz agent/join.py:
    _post_join 6 attempts x 15 s + up to 22.5 s of backoff, then _start_agent
    windows: three schtasks calls at up to 20 s each + a 2 s settle + the
    25 s first-checkin wait) with margin, and stay bounded."""
    post_join_worst_s = 6 * 15.0 + (1.5 + 3.0 + 4.5 + 6.0 + 7.5)
    start_agent_worst_s = 3 * 20.0 + 2.0 + 25.0
    agent_worst_case_s = post_join_worst_s + start_agent_worst_s
    assert agent_worst_case_s == 199.5  # about 200 s
    assert server.PREBIND_JOIN_TIMEOUT_S >= agent_worst_case_s
    assert server.PREBIND_JOIN_TIMEOUT_S <= agent_worst_case_s + 120.0


def test_window_is_coherent_with_the_engine_open_budget():
    """Cross-repo contract: the engine's console-open budget (huitz
    engine/workshop.py OPEN_TOTAL_WAIT_S, default 420 s) must cover this
    portal's worst-case open job -- the qga boot wait (guest.wait_ready's
    default timeout) + the join window + a 30 s mint margin -- with
    headroom, so the engine never abandons an open job the portal is still
    legitimately running."""
    boot_wait_s = inspect.signature(guest.wait_ready).parameters[
        "timeout_s"].default
    assert boot_wait_s == 120
    engine_open_budget_s = 420.0  # huitz engine/workshop.py OPEN_TOTAL_WAIT_S
    mint_margin_s = 30.0
    portal_worst_case_s = boot_wait_s + server.PREBIND_JOIN_TIMEOUT_S + mint_margin_s
    assert portal_worst_case_s <= engine_open_budget_s
    assert engine_open_budget_s - portal_worst_case_s <= 120.0
