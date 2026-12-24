"""Wave-4 bug-hunt regressions (branch fix/wave1-bug-hunt).

1. The per-pool guac_security override (e.g. "nla") never reached guacd on
   the claim/open/reconnect/validate paths: provision.mint_session_url
   rebuilds its config from the stored entry and dropped guac_security, so
   every minted token fell back to security="tls". Found live: PUT
   /api/admin/pools/<code> {"guac_security": "nla"} persisted, yet the next
   mint still produced guacd "Security mode: TLS" (the box itself does NLA
   fine — direct xfreerdp /sec:nla completed CredSSP). Fixed by carrying
   guac_security on the entry (provision.make_entry), passing it through in
   provision.mint_session_url, and refreshing it from the live pool config
   in server.mint_session_url so a PUT after provisioning takes effect on
   the next mint (and clearing it reverts to the TLS default).

All offline: Proxmox/Guacamole calls are stubbed.
"""
import base64
import hashlib
import hmac
import json

import pytest

import provision
import server


def _entry(**over):
    entry = {"vmid": 20001, "student_id": "student-1", "uid": "u1",
             "claimed": True, "pool_code": "POOL1", "access_method": "rdp",
             "template_vm_username": "CRIMSONCELL\\Administrator",
             "template_vm_password": "pw",
             "template_vm_domain": "",
             "expires_at": 9999999999, "created_at": 1}
    entry.update(over)
    return entry


def _stub_proxmox(monkeypatch):
    monkeypatch.setattr(provision, "get_vm_ip",
                        lambda proxmox, config, vmid, timeout=None: "10.0.0.5")

    class _Current:
        def get(self):
            return {"status": "running"}

    class _Status:
        current = _Current()

    class _Qemu:
        status = _Status()

    class _Node:
        def qemu(self, vmid):
            return _Qemu()

    class _Nodes:
        def __call__(self, node):
            return _Node()

    class _Prox:
        nodes = _Nodes()

    monkeypatch.setattr(provision, "get_proxmox_client", lambda config: _Prox())


def test_mint_session_url_passes_entry_guac_security_through(monkeypatch):
    seen = {}

    def fake_generate(config, target_ip, student_id):
        seen["config"] = config
        return "http://guac/token=x", 0

    monkeypatch.setattr(provision, "generate_guac_url", fake_generate)
    _stub_proxmox(monkeypatch)
    provision.mint_session_url(_entry(guac_security="nla"), 7200)
    assert seen["config"].get("guac_security") == "nla"


def test_mint_session_url_without_override_keeps_default(monkeypatch):
    seen = {}

    def fake_generate(config, target_ip, student_id):
        seen["config"] = config
        return "http://guac/token=x", 0

    monkeypatch.setattr(provision, "generate_guac_url", fake_generate)
    _stub_proxmox(monkeypatch)
    provision.mint_session_url(_entry(), 7200)
    assert not seen["config"].get("guac_security")


def test_server_mint_refreshes_override_from_live_pool_config(monkeypatch):
    """Admin PUT after provisioning must affect the next mint — the exact
    live flow that previously kept minting TLS."""
    captured = {}

    def fake_mint(entry, ttl, **kw):
        captured["entry"] = entry
        return "url"

    monkeypatch.setattr(server, "pool_config",
                        lambda code: {"guac_security": "nla"} if code == "POOL1" else {})
    monkeypatch.setattr(provision, "mint_session_url", fake_mint)
    assert server.mint_session_url(_entry(), 7200) == "url"
    assert captured["entry"]["guac_security"] == "nla"


def test_server_mint_clears_stale_override_when_pool_unset(monkeypatch):
    captured = {}

    def fake_mint(entry, ttl, **kw):
        captured["entry"] = entry
        return "url"

    monkeypatch.setattr(server, "pool_config", lambda code: {})
    monkeypatch.setattr(provision, "mint_session_url", fake_mint)
    server.mint_session_url(_entry(guac_security="nla"), 7200)
    assert not captured["entry"]["guac_security"]


def test_minted_token_payload_carries_pool_override(monkeypatch):
    """Full path: live pool override -> server mint -> real
    generate_guac_url -> decrypted token payload carries security="nla"
    (live finding: it carried "tls")."""
    captured = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"authToken": "tok"}

    def fake_post(url, data=None, timeout=None):
        captured["data"] = data["data"]
        return _Resp()

    monkeypatch.setattr(provision.requests, "post", fake_post)
    monkeypatch.setattr(server, "pool_config", lambda code: {"guac_security": "nla"})
    _stub_proxmox(monkeypatch)

    url = server.mint_session_url(_entry(), 7200)
    assert url.endswith("token=tok")

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    raw = base64.b64decode(captured["data"])
    key = bytes.fromhex("0" * 32)  # conftest GUACAMOLE_KEY
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    payload = padded[:-padded[-1]]
    sig, body = payload[:32], payload[32:]
    assert hmac.new(key, body, hashlib.sha256).digest() == sig
    params = next(iter(json.loads(body.decode())["connections"].values()))["parameters"]
    assert params["security"] == "nla"
    # the wave-3 domain split still applies on the same path
    assert params["domain"] == "CRIMSONCELL"
    assert params["username"] == "Administrator"
