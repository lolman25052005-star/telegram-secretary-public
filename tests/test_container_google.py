"""Google packaging contracts with real temporary placeholders; no Docker or OAuth."""
from contextlib import redirect_stdout
import fnmatch
import importlib
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MODULES = ("google_client", "google_state", "google_service", "google_runtime", "google_menu",
                   "calendar_intent", "calendar_business", "owner_calendar_voice")
SPEC = importlib.util.spec_from_file_location("google_container_checks", ROOT / "scripts/check_container.py")
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)


class GoogleContainerTests(unittest.TestCase):
    def test_runtime_image_copies_every_optional_module_explicitly(self):
        source = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        base = source.split("FROM base AS test", 1)[0]
        copies = {name for line in base.splitlines() if line.startswith("COPY ")
                  for name in line.split()[1:-1]}
        for module in RUNTIME_MODULES:
            self.assertIn(module + ".py", copies)
            self.assertTrue((ROOT / (module + ".py")).is_file())
        self.assertNotIn(".", copies)
        self.assertNotIn("google_credentials", copies)
        self.assertIn("USER 10001:10001", base)
        test_stage = source.split("FROM base AS test", 1)[1].split("FROM base AS runtime", 1)[0]
        for fixture in ("compose.staging.yml", "Dockerfile", ".dockerignore", ".gitignore"):
            self.assertIn(fixture, test_stage)

    def test_docker_context_only_allows_named_modules_and_required_offline_test_fixture(self):
        rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        self.assertEqual(rules[0], "**")
        for module in RUNTIME_MODULES:
            self.assertIn("!" + module + ".py", rules)
        self.assertIn("!tests/owner_response_fixtures.py", rules)
        self.assertNotIn("!*.py", rules)
        self.assertFalse(any(rule.startswith("!") and ("credentials" in rule or "token" in rule)
                             for rule in rules))

    def test_compose_mounts_google_as_file_and_keeps_all_existing_enable_defaults(self):
        source = (ROOT / "compose.staging.yml").read_text(encoding="utf-8")
        environment = source.split("    environment:\n", 1)[1].split("    secrets:\n", 1)[0]
        self.assertIn("      GOOGLE_CREDENTIALS_FILE: /run/secrets/google_credentials\n", environment)
        self.assertIn("      SECRETARY_GOOGLE_ENABLED: ${SECRETARY_GOOGLE_ENABLED:-0}\n", environment)
        for flag in ("SECRETARY_GROK_ENABLED", "SECRETARY_VOICE_ENABLED", "SECRETARY_OWNER_ASK_ENABLED"):
            self.assertIn("${" + flag + ":-0}", environment)
        self.assertNotIn("GOOGLE_REFRESH_TOKEN", environment)
        self.assertNotIn("GOOGLE_CLIENT_SECRET", environment)
        self.assertIn("      - google_credentials\n", source)
        self.assertIn("  google_credentials:\n    file: "
                      "${STAGING_SECRETS_DIR:?Set a private directory outside the repository}/google_credentials\n", source)

    def test_checker_forces_google_off_and_writes_only_empty_offline_bundle(self):
        paths, commands = [], []
        def run(*arguments, **kwargs):
            commands.append(arguments)
            if arguments[:2] != ("docker", "compose"):
                return
            environment = kwargs["env"]
            self.assertEqual(environment["SECRETARY_GOOGLE_ENABLED"], "0")
            self.assertEqual(environment["SECRETARY_GROK_ENABLED"], "0")
            directory = Path(environment["STAGING_SECRETS_DIR"])
            paths.append(directory)
            self.assertEqual((directory / "google_credentials").read_bytes(), b"{}")
            self.assertIn("network_mode: none", (directory / "override.yml").read_text(encoding="utf-8"))
        with patch.dict(os.environ, {"SECRETARY_GOOGLE_ENABLED": "1", "SECRETARY_GROK_ENABLED": "1"}), \
             patch.object(checks, "run", side_effect=run), \
             patch.object(checks, "read_command", side_effect=AssertionError("No real Docker")), \
             redirect_stdout(io.StringIO()):
            checks.run_checks()
        self.assertTrue(paths)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertTrue(any(args[-2:] == ("down", "--volumes") for args in commands))

    def test_credential_filenames_are_ignored_without_hiding_all_json(self):
        rules = [line for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
                 if line and not line.startswith(("#", "!"))]
        for name in ("google_credentials", "google_credentials.runtime.json", "client_secret_123.json",
                     "token.json", "token-owner.json", "oauth_token_staging.json", "authorizations.json"):
            self.assertTrue(any(fnmatch.fnmatchcase(name, rule) for rule in rules), name)
        for name in ("manifest.json", "settings.json", "synthetic_fixture.json"):
            self.assertFalse(any(fnmatch.fnmatchcase(name, rule) for rule in rules), name)
        self.assertNotIn("*.json", rules)

    def test_packaged_google_modules_import_without_network_or_client_construction(self):
        with patch("socket.create_connection", side_effect=AssertionError("Offline only")), \
             patch("socket.socket.connect", side_effect=AssertionError("Offline only")), \
             patch("httpx.AsyncClient", side_effect=AssertionError("No import-time HTTP client")):
            for name in RUNTIME_MODULES:
                self.assertIsNotNone(importlib.import_module(name))


if __name__ == "__main__":
    unittest.main()
