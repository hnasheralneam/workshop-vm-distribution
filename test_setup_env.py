"""Offline regression test for deploy/setup.sh write_env (#146/#118).

Run with the portal's venv: ``./venv/bin/python -m unittest test_setup_env -v``.
No Proxmox, Docker, or systemd: the write_env() function is extracted from
deploy/setup.sh and executed standalone in bash with a temp output path.
"""
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP_SH = Path(__file__).resolve().parent / "deploy" / "setup.sh"


def _write_env_function_src():
    """Extract the VERIFY_SSL config-section default plus the write_env()
    function from deploy/setup.sh so they can run standalone (sourcing the
    whole script would provision docker, apt packages and a systemd unit).
    The default assignment is taken from the script itself, so the test
    exercises the real defaulting logic rather than a copy of it."""
    src = SETUP_SH.read_text(encoding="utf-8")
    verify_line = next(
        ln for ln in src.splitlines() if ln.startswith("VERIFY_SSL=")
    )
    start = src.index("write_env() {")
    end = src.index("\n}", start) + 2  # through the closing brace
    return verify_line + "\n" + src[start:end]


class WriteEnvVerifySslTests(unittest.TestCase):
    def _run_write_env(self, extra_env):
        """Run the extracted write_env in bash and return the .env text."""
        function_src = _write_env_function_src()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / ".env"
            env = {
                "PROXMOX_URL": "https://pve.example.invalid",
                "PROXMOX_USER": "root@pam",
                "PROXMOX_SOURCE_NODE": "proxmox",
                "PUBLIC_GUAC_URL": "http://guac.example.invalid",
                "INTERNAL_GUAC_URL": "http://127.0.0.1:8080/guacamole",
                "GUAC_JSON_KEY": "0123456789abcdef",
                "PORT": "5000",
                "ADMIN_PASSWORD": "",
            }
            env.update(extra_env)
            # Drop VERIFY_SSL from the inherited environment unless the
            # test explicitly sets it, so the default path is exercised.
            run_env = {k: v for k, v in os.environ.items() if k != "VERIFY_SSL"}
            run_env.update(env)
            wrapper = function_src + "\nwrite_env " + shlex.quote(str(out)) + "\n"
            subprocess.run(["bash", "-c", wrapper], check=True, env=run_env,
                           capture_output=True, text=True)
            return out.read_text(encoding="utf-8")

    def test_verify_ssl_defaults_to_false_when_unset(self):
        env_text = self._run_write_env({})
        self.assertIn('VERIFY_SSL="false"', env_text)

    def test_verify_ssl_honors_operator_true(self):
        """#146/#118: an operator-supplied VERIFY_SSL must reach the .env
        instead of being overwritten with a hardcoded false."""
        env_text = self._run_write_env({"VERIFY_SSL": "true"})
        self.assertIn('VERIFY_SSL="true"', env_text)
        self.assertNotIn('VERIFY_SSL="false"', env_text)

    def test_verify_ssl_honors_operator_truthy_aliases(self):
        # provision.py parses true/1/yes (case-insensitive) as verified.
        for value in ("1", "yes", "TRUE"):
            with self.subTest(value=value):
                env_text = self._run_write_env({"VERIFY_SSL": value})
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
        values = dotenv_values(stream=StringIO(self._run_write_env(settings)))
        for name, value in settings.items():
            self.assertEqual(values[name], value)
        self.assertNotIn("PUBLIC_URL", values)


if __name__ == "__main__":
    unittest.main()
