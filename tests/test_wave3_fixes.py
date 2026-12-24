"""Wave-3 fixes: RDP console logons on domain-controller templates.

Root cause (verified live on template-185 clones, 2026-12-24): the portal
minted guac RDP connections with the pool's backslash-qualified username
("CRIMSONCELL\\iiswebadmin") in the "username" parameter and no "domain"
parameter. Windows then runs the logon in the MACHINE's local domain; on a
domain controller no local accounts exist, so the interactive logon fails
with STATUS_NO_SUCH_USER (Security 4625, substatus 0xC0000064, target
domain = machine name) and the half-built session is torn down ~30s later
with ERRINFO_LOGOFF_BY_USER. CredSSP/NLA aborts pre-validation on the same
bad name, which guacd's FreeRDP 2.11.7 mislabels as "Credentials expired".
Fix: split DOMAIN\\user into guac's separate "domain" + "username"
parameters (or take an explicit template_vm_domain), proven live to produce
a full "Session logon succeeded" + shell start.
"""
import base64
import hashlib
import hmac
import json

import pytest

import provision


def _guac_config(**over):
    cfg = provision.build_config({
        "template_vm_access_method": "rdp",
        "template_vm_id": 100,
        "template_vm_username": "u",
        "template_vm_password": "p",
        "guac_link_ttl_seconds": 7200,
        "vm_count": 1,
    })
    cfg.update(over)
    return cfg


def _mint_payload(monkeypatch, config):
    """Capture and decrypt the token payload generate_guac_url posts."""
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
    url, _expires = provision.generate_guac_url(config, "10.0.0.5", "student-1")
    assert url.endswith("token=tok")

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    raw = base64.b64decode(captured["data"])
    key = bytes.fromhex(config["guacamole_key"])
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    payload = padded[:-padded[-1]]
    sig, body = payload[:32], payload[32:]
    assert hmac.new(key, body, hashlib.sha256).digest() == sig
    return json.loads(body.decode())


def _params(payload):
    return next(iter(payload["connections"].values()))["parameters"]


def test_backslash_username_splits_into_domain_and_username(monkeypatch):
    cfg = _guac_config(template_vm_username="CRIMSONCELL\\iiswebadmin")
    p = _params(_mint_payload(monkeypatch, cfg))
    assert p["domain"] == "CRIMSONCELL"
    assert p["username"] == "iiswebadmin"
    assert p["password"] == "p"


def test_explicit_domain_field_wins_over_backslash_split(monkeypatch):
    cfg = _guac_config(template_vm_username="CRIMSONCELL\\iiswebadmin",
                       template_vm_domain="OTHERDOM")
    p = _params(_mint_payload(monkeypatch, cfg))
    assert p["domain"] == "OTHERDOM"
    # explicit domain set: the username is passed through untouched
    assert p["username"] == "CRIMSONCELL\\iiswebadmin"


def test_explicit_domain_with_plain_username(monkeypatch):
    cfg = _guac_config(template_vm_username="iiswebadmin",
                       template_vm_domain="CRIMSONCELL")
    p = _params(_mint_payload(monkeypatch, cfg))
    assert p["domain"] == "CRIMSONCELL"
    assert p["username"] == "iiswebadmin"


def test_plain_username_without_domain_carries_no_domain_param(monkeypatch):
    p = _params(_mint_payload(monkeypatch, _guac_config()))
    assert "domain" not in p
    assert p["username"] == "u"


def test_non_rdp_methods_never_split_or_carry_domain(monkeypatch):
    for method in ("ssh", "vnc"):
        cfg = _guac_config(template_vm_access_method=method,
                           template_vm_username="CRIMSONCELL\\iiswebadmin",
                           template_vm_domain="CRIMSONCELL")
        p = _params(_mint_payload(monkeypatch, cfg))
        assert "domain" not in p
        assert p["username"] == "CRIMSONCELL\\iiswebadmin"


def test_domain_field_must_be_a_string():
    with pytest.raises(ValueError):
        provision.require_string_fields({"template_vm_domain": True})
    provision.require_string_fields({"template_vm_domain": "CRIMSONCELL"})
    provision.require_string_fields({"template_vm_domain": None})


def test_domain_field_is_optional_config_not_required():
    assert "template_vm_domain" not in provision.TEMPLATE_FIELDS
    assert "template_vm_domain" in provision.STRING_FIELDS
    assert "template_vm_domain" in provision.default_config()
    cfg = provision.build_config({"template_vm_domain": "CRIMSONCELL"})
    assert cfg["template_vm_domain"] == "CRIMSONCELL"


def test_mint_session_url_passes_entry_domain_through(monkeypatch):
    """The /api/open/<uid> path rebuilds config from the stored entry."""
    seen = {}

    def fake_generate(config, target_ip, student_id):
        seen["username"] = config["template_vm_username"]
        seen["domain"] = config.get("template_vm_domain")
        return "http://guac/token=x", 0

    monkeypatch.setattr(provision, "generate_guac_url", fake_generate)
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
    entry = {"vmid": 20001, "access_method": "rdp",
             "template_vm_username": "CRIMSONCELL\\iiswebadmin",
             "template_vm_password": "P@ssw0rd",
             "template_vm_domain": ""}
    provision.mint_session_url(entry, 7200)
    assert seen["username"] == "CRIMSONCELL\\iiswebadmin"
    assert not seen["domain"]  # "" or None: build_config drops empty values
