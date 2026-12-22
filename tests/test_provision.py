"""Cloning against a fake Proxmox, no network."""
from unittest import mock

import pytest

import provision


@pytest.mark.parametrize("pool, expected", [("", {}), ("lab", {"pool": "lab"})])
def test_clone_passes_the_resource_pool_only_when_set(monkeypatch, pool, expected):
    monkeypatch.setattr(provision, "WORKSHOP_POOL", pool)
    proxmox = mock.MagicMock()
    proxmox.cluster.nextid.get.return_value = "100"
    proxmox.cluster.resources.get.return_value = []
    provision.clone_template(proxmox, {"proxmox_node": "n", "template_vm_id": 1},
                             "s1", lambda message: None)
    kwargs = proxmox.nodes.return_value.qemu.return_value.clone.post.call_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "pool"} == expected
