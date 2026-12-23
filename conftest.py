"""Dummy settings so the suite runs without a .env and never uses a real one.

load_dotenv() does not override variables that are already set."""
import os

os.environ.update({
    "PROXMOX_URL": "https://proxmox.invalid:8006",
    "PROXMOX_USER": "test@pve",
    "PROXMOX_TOKEN_NAME": "test",
    "PROXMOX_TOKEN_SECRET": "test",
    "PROXMOX_NODE": "pve",
    "GUACAMOLE_URL": "https://guac.invalid/guacamole",
    "GUACAMOLE_INTERNAL_URL": "https://guac.invalid/guacamole",
    "GUACAMOLE_KEY": "0" * 32,
    "WORKSHOP_POOL": "",
    # No background reaper thread during tests: they patch POOL_FILE per
    # test and must not race a thread reading it.
    "REAP_INTERVAL_SECONDS": "0",
})

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _build_records_in_tmp(tmp_path, monkeypatch):
    import provision
    monkeypatch.setattr(provision, "BUILDING_FILE", tmp_path / "building.json")
