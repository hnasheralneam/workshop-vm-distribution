"""Offline regression tests for deploy/setup.sh (default_var + write_env).

Run with the portal's venv: ``./venv/bin/python -m unittest test_setup_env -v``
or as part of the pytest suite. No Proxmox, Docker, or systemd: the functions
are extracted from deploy/setup.sh and executed standalone in bash with temp
paths, so the tests exercise the real script logic rather than a copy of it.
"""
import os
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP_SH = Path(__file__).resolve().parent / "deploy" / "setup.sh"

# Variables the script's configuration section manages; filtered out of the
# inherited environment so each test controls them explicitly (conftest sets
# dummy values for the pytest run).
MANAGED = {
    "VERIFY_SSL", "PROXMOX_URL", "PROXMOX_USER", "PROXMOX_SOURCE_NODE",
    "PROXMOX_NODE", "PROXMOX_TOKEN_NAME", "PROXMOX_TOKEN_SECRET",
    "INTERNAL_GUAC_URL", "PUBLIC_GUAC_URL", "GUACAMOLE_INTERNAL_URL",
    "GUACAMOLE_URL", "GUAC_JSON_KEY", "GUACAMOLE_KEY", "ADMIN_PASSWORD",
    "PORT", "WORKSHOP_POOL", "PUBLIC_URL", "PORTAL_API_SECRET",
    "PREBIND_COMMAND", "PREBIND_COMMAND_WINDOWS", "ENV_FILE", "APP_DIR",
}

BASE_ENV = {
    "PROXMOX_URL": "https://pve.example.invalid",
    "PROXMOX_USER": "root@pam",
    "PROXMOX_SOURCE_NODE": "proxmox",
    "PROXMOX_TOKEN_NAME": "tok",
    "PROXMOX_TOKEN_SECRET": "sekrit",
    "PUBLIC_GUAC_URL": "http://guac.example.invalid",
    "INTERNAL_GUAC_URL": "http://127.0.0.1:8080/guacamole",
    "GUAC_JSON_KEY": "0123456789abcdef",
    "PORT": "5000",
    "ADMIN_PASSWORD": "pw",
}


def _extract_function(src, name):
    """Extract ``name() { ... }``; inner braces stay indented in the script,
    so the first column-0 closing brace ends the function."""
    start = src.index(f"{name}() {{")
    end = src.index("\n}", start) + 2  # through the closing brace
    return src[start:end]


def _config_src():
    """default_var() plus its call lines and the optional-settings loop, so
    tests exercise the real resolution logic (exported env -> previous .env
    -> default) instead of a copy of it."""
    src = SETUP_SH.read_text(encoding="utf-8")
    lines = src.splitlines()
    calls = [ln for ln in lines if ln.startswith("default_var ")]
    start = next(i for i, ln in enumerate(lines)
                 if ln.startswith("for name in WORKSHOP_POOL"))
    loop = lines[start:start + 3]
    assert loop[-1] == "done", loop
    return "\n".join([_extract_function(src, "default_var"), *calls, *loop]) + "\n"


class SetupEnvTests(unittest.TestCase):
    def _run_setup_env(self, extra_env, prev_text=None):
        """Run the extracted config resolution + write_env in bash against a
        temp .env (prev_text pre-seeds it, mirroring a re-run) and return
        (file text, file mode)."""
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            if prev_text is not None:
                env_path.write_text(prev_text, encoding="utf-8")
            wrapper = (
                f"ENV_FILE={shlex.quote(str(env_path))}\n"
                + _config_src()
                + _extract_function(SETUP_SH.read_text(encoding="utf-8"), "write_env")
                + f"\nwrite_env {shlex.quote(str(env_path))}\n"
            )
            run_env = {k: v for k, v in os.environ.items() if k not in MANAGED}
            run_env.update(extra_env)
            subprocess.run(["bash", "-c", wrapper], check=True, env=run_env,
                           capture_output=True, text=True)
            return (env_path.read_text(encoding="utf-8"),
                    stat.S_IMODE(env_path.stat().st_mode))

    def test_verify_ssl_defaults_to_false_when_unset(self):
        env_text, _ = self._run_setup_env(dict(BASE_ENV))
        self.assertIn('VERIFY_SSL="false"', env_text)

    def test_verify_ssl_honors_operator_true(self):
        """#146/#118: an operator-supplied VERIFY_SSL must reach the .env
        instead of being overwritten with a hardcoded false."""
        env_text, _ = self._run_setup_env({**BASE_ENV, "VERIFY_SSL": "true"})
        self.assertIn('VERIFY_SSL="true"', env_text)
        self.assertNotIn('VERIFY_SSL="false"', env_text)

    def test_verify_ssl_honors_operator_truthy_aliases(self):
        # provision.py parses true/1/yes (case-insensitive) as verified.
        for value in ("1", "yes", "TRUE"):
            with self.subTest(value=value):
                env_text, _ = self._run_setup_env({**BASE_ENV, "VERIFY_SSL": value})
                self.assertIn(f'VERIFY_SSL="{value}"', env_text)

    def test_optional_settings_survive_the_round_trip(self):
        from io import StringIO
        from dotenv import dotenv_values
        settings = {
            "PREBIND_COMMAND": "/opt/join --name 'a b' --code {code}",
            "PREBIND_COMMAND_WINDOWS": r"python C:\ProgramData\agent.pyz --code {code}",
            "PORTAL_API_SECRET": "s$cret&/x",
            "WORKSHOP_POOL": "workshop",
        }
        env_text, _ = self._run_setup_env({**BASE_ENV, **settings})
        values = dotenv_values(stream=StringIO(env_text))
        for name, value in settings.items():
            self.assertEqual(values[name], value)
        self.assertNotIn("PUBLIC_URL", values)

    def test_rerun_reuses_secrets_and_preserves_unknown_keys(self):
        """Re-running setup.sh must not rotate credentials or drop settings:
        round 2 with an empty environment reproduces round 1's values and
        keeps keys write_env does not manage."""
        from io import StringIO
        from dotenv import dotenv_values
        settings = {
            "PREBIND_COMMAND": "/opt/join --name 'a b' --code {code}",
            "PREBIND_COMMAND_WINDOWS": r"python C:\ProgramData\agent.pyz --code {code}",
            "PORTAL_API_SECRET": "s$cret&/x",
            "WORKSHOP_POOL": "workshop",
            "PUBLIC_URL": "https://portal.example",
        }
        first, _ = self._run_setup_env({**BASE_ENV, **settings})
        # The operator adds unmanaged keys between runs.
        prev = first + "MAX_VMS=7\nVMID_START=300\n"
        second, mode = self._run_setup_env({}, prev_text=prev)
        first_values = dotenv_values(stream=StringIO(first))
        second_values = dotenv_values(stream=StringIO(second))
        for name, value in first_values.items():
            if name and not name.startswith("#"):
                self.assertEqual(second_values.get(name), value, name)
        self.assertEqual(second_values.get("MAX_VMS"), "7")
        self.assertEqual(second_values.get("VMID_START"), "300")
        # Secrets are reused, not regenerated.
        self.assertEqual(second_values.get("GUACAMOLE_KEY"), BASE_ENV["GUAC_JSON_KEY"])
        self.assertEqual(second_values.get("ADMIN_PASSWORD"), BASE_ENV["ADMIN_PASSWORD"])
        self.assertEqual(second_values.get("PROXMOX_TOKEN_SECRET"), "sekrit")
        self.assertEqual(mode, 0o600)

    def test_exported_environment_wins_over_previous_env(self):
        prev = ('PROXMOX_URL="10.9.9.9"\n'
                "WORKSHOP_POOL='workshop'\n"
                'ADMIN_PASSWORD="oldpw"\n')
        env_text, _ = self._run_setup_env(
            {**BASE_ENV, "PROXMOX_URL": "https://new.example.invalid"},
            prev_text=prev)
        # Exported values win over the previous .env.
        self.assertIn('PROXMOX_URL="https://new.example.invalid"', env_text)
        self.assertNotIn("10.9.9.9", env_text)
        self.assertIn('ADMIN_PASSWORD="pw"', env_text)
        self.assertNotIn("oldpw", env_text)
        # A setting only present in the previous .env is still reused.
        self.assertIn("WORKSHOP_POOL='workshop'", env_text)

    def test_write_env_creates_the_file_0600(self):
        _, mode = self._run_setup_env(dict(BASE_ENV))
        self.assertEqual(mode, 0o600)

    def test_compose_yaml_is_0600_and_embeds_the_key(self):
        src = SETUP_SH.read_text(encoding="utf-8")
        function_src = _extract_function(src, "module_guac_compose")
        with tempfile.TemporaryDirectory() as tmp:
            stack = Path(tmp) / "guacamole_stack"
            wrapper = (
                f"SCRIPT_DIR={shlex.quote(str(SETUP_SH.parent))}\n"
                f"GUAC_STACK_DIR={shlex.quote(str(stack))}\n"
                "GUAC_JSON_KEY=deadbeefcafe\n"
                + function_src
                + "\nmodule_guac_compose\n"
            )
            run_env = {k: v for k, v in os.environ.items() if k not in MANAGED}
            subprocess.run(["bash", "-c", wrapper], check=True, env=run_env,
                           capture_output=True, text=True)
            compose = stack / "compose.yaml"
            self.assertTrue(compose.exists())
            self.assertEqual(stat.S_IMODE(compose.stat().st_mode), 0o600)
            self.assertIn("deadbeefcafe", compose.read_text(encoding="utf-8"))

    def test_setup_script_prints_no_secrets_and_points_at_the_env_file(self):
        src = SETUP_SH.read_text(encoding="utf-8")
        self.assertNotIn("GUAC_JSON_KEY_HINT", src)
        self.assertNotIn("ADMIN_PASSWORD (generated", src)
        self.assertNotIn('= $ADMIN_PASSWORD"', src)
        # Decision: the operator is told where the password lives and given
        # the command to output it.
        self.assertIn("sudo grep '^ADMIN_PASSWORD='", src)


if __name__ == "__main__":
    unittest.main()
