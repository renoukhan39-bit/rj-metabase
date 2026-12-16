import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from compose import render, unique_keys


class WorkspaceDeploymentTest(unittest.TestCase):
    def test_setup_is_private_and_live_hosts_have_exact_routes(self):
        project = render({"domain": "example.com", "workspaces": {"first": "setup", "second": "live"}})
        services = project["services"]
        self.assertEqual(services["app-first"]["ports"], [{"target": 8080, "host_ip": "127.0.0.1"}])
        self.assertNotIn("ports", services["app-second"])
        self.assertEqual(set(services["gateway"]["networks"]), {"ingress", "web-second"})
        source = services["gateway"]["configs"][0]["source"]
        routes = project["configs"][source]["content"]
        self.assertIn("second.example.com {", routes)
        self.assertIn("reverse_proxy app-second:8080", routes)
        self.assertNotIn("first", routes)
        self.assertNotIn("*.", routes)
        self.assertIn("respond @setup 403", routes)

    def test_domain_change_reconfigures_gateway_without_moving_workspace_data(self):
        workspaces = {"acme": "live"}
        old = render({"domain": "old.example", "workspaces": workspaces})
        new = render({"domain": "new.example", "workspaces": workspaces})
        self.assertNotEqual(old["services"]["gateway"]["configs"], new["services"]["gateway"]["configs"])
        self.assertEqual(old["services"]["db-acme"], new["services"]["db-acme"])

    def test_workspaces_do_not_share_networks_storage_or_credentials(self):
        ids = ["first-co", "second"]
        project = render({"domain": "localhost", "workspaces": dict.fromkeys(ids, "live")})
        services = project["services"]
        for workspace in ids:
            app = services[f"app-{workspace}"]
            db = services[f"db-{workspace}"]
            env = app["environment"]
            self.assertEqual(env["MB_DB_HOST"], f"db-{workspace}")
            self.assertEqual(env["MB_SITE_URL"], f"https://{workspace}.localhost")
            self.assertEqual(app["depends_on"], {env["MB_DB_HOST"]: {"condition": "service_healthy"}})
            self.assertEqual(db["environment"]["POSTGRES_PASSWORD"], env["MB_DB_PASS"])
            self.assertEqual(len(db["networks"]), 1)
            self.assertTrue(project["networks"][db["networks"][0]]["internal"])
            self.assertIn(db["networks"][0], app["networks"])
            self.assertNotIn(db["networks"][0], services["gateway"]["networks"])
            self.assertNotIn("ports", db)
        first = services["app-first-co"]
        second = services["app-second"]
        self.assertTrue(set(first["networks"]).isdisjoint(second["networks"]))
        for setting in ["MB_DB_PASS", "MB_ENCRYPTION_SECRET_KEY"]:
            self.assertNotEqual(first["environment"][setting], second["environment"][setting])
            self.assertIn("${RJ_FIRST_CO_", first["environment"][setting])
            self.assertIn(":?", first["environment"][setting])
        self.assertNotEqual(services["db-first-co"]["volumes"], services["db-second"]["volumes"])

    def test_publish_and_add_workspace_preserve_existing_application_data(self):
        setup = render({"domain": "localhost", "workspaces": {"acme": "setup"}})
        live = render({"domain": "localhost", "workspaces": {"new": "setup", "acme": "live"}})
        self.assertEqual(setup["name"], live["name"])
        self.assertEqual(setup["services"]["db-acme"], live["services"]["db-acme"])
        setup_app = setup["services"]["app-acme"].copy()
        del setup_app["ports"]
        self.assertEqual(setup_app, live["services"]["app-acme"])

    def test_invalid_inventories(self):
        invalid = [
            {}, [], {"domain": "localhost", "workspaces": []},
            {"domain": "localhost", "workspaces": {}},
            {"domain": "localhost", "workspaces": {"a": "published"}},
            {"domain": "localhost", "workspaces": {"a_b": "setup"}},
            {"domain": "localhost", "workspaces": {"A": "setup"}},
            {"domain": "x\n}", "workspaces": {"a": "live"}},
            {"domain": "a..test", "workspaces": {"a": "setup"}},
            {"domain": ".".join(["a" * 63] * 4), "workspaces": {"a": "live"}},
            {"domain": "localhost", "workspaces": {"x" * 64: "live"}},
        ]
        for inventory in invalid:
            with self.subTest(inventory=inventory), self.assertRaises(ValueError):
                render(inventory)
        with self.assertRaisesRegex(ValueError, "duplicate inventory key"):
            json.loads('{"workspaces":{"a":"setup","a":"live"}}', object_pairs_hook=unique_keys)

    def test_cli_rejects_invalid_inventory_without_emitting_a_project(self):
        with tempfile.TemporaryDirectory() as directory:
            inventory = Path(directory) / "inventory.json"
            inventory.write_text('{"domain":"localhost","workspaces":{"a":"staging"}}')
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("compose.py")), str(inventory)],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("expected setup or live", result.stderr)


if __name__ == "__main__":
    unittest.main()
