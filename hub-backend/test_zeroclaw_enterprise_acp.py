"""ZeroClaw receives the assigned model through its scoped environment."""
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
import unittest

from app.services import enterprise_acp


class ZeroClawRouteTests(unittest.TestCase):
    def test_scoped_route_and_dispatchable_agent(self):
        prefix = "ZEROCLAW_providers__models__custom__soduwork__"
        host = {"PATH": "os-path", "ZEROCLAW_CONFIG_DIR": "foreign",
                prefix + "api_key": "foreign", "OPENAI_API_KEY": "foreign"}
        llm = {"base": "http://127.0.0.1:65432/v1", "model": 'team/"chat"', "key": "scoped-value"}
        with TemporaryDirectory() as root:
            env = enterprise_acp.isolated_environment(host, "zeroclaw")
            enterprise_acp.configure("zeroclaw", env, llm, root, "job-1")
            home = Path(env["ZEROCLAW_CONFIG_DIR"])
            self.assertEqual(home, Path(env["HOME"]))
            self.assertEqual(env["ZEROCLAW_DATA_DIR"], str(home / "data"))
            self.assertEqual(env[prefix + "uri"], llm["base"])
            self.assertEqual(env[prefix + "model"], llm["model"])
            self.assertEqual(env[prefix + "api_key"], llm["key"])
            self.assertNotIn("OPENAI_API_KEY", env)
            raw = (home / "config.toml").read_text(encoding="utf-8")
            for value in llm.values():
                self.assertNotIn(value, raw)
            config = tomllib.loads(raw)
            self.assertEqual(config["schema_version"], 4)
            self.assertEqual(list(config["agents"]), ["soduwork"])
            agent = config["agents"]["soduwork"]
            self.assertTrue(agent["enabled"])
            self.assertEqual(agent["model_provider"], "custom.soduwork")
            self.assertIn("soduwork", config["providers"]["models"]["custom"])
            self.assertIn(agent["risk_profile"], config["risk_profiles"])
            self.assertIn(agent["runtime_profile"], config["runtime_profiles"])

    def test_keyless_route_drops_previous_key(self):
        credential = "ZEROCLAW_providers__models__custom__soduwork__api_key"
        with TemporaryDirectory() as root:
            env = {credential: "previous-key"}
            enterprise_acp.configure("zeroclaw", env, {
                "base": "http://127.0.0.1:65432/v1", "model": "anonymous", "key": "", "localOnly": True,
            }, root, "local-job")
            self.assertNotIn(credential, env)
            self.assertNotIn("api_key", (Path(env["HOME"]) / "config.toml").read_text(encoding="utf-8"))
