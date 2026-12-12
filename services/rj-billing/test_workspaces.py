import unittest
from workspaces import attach


class Integration(unittest.TestCase):
    def project(self):
        project = {"services": {"gateway": {"configs": [{"source": "old"}], "networks": ["web-beta"]}},
                   "configs": {"old": {"content": "beta.example.org {\n\treverse_proxy app-beta:8080\n}\n"}},
                   "volumes": {}}
        for slug in ("first", "beta"):
            project["services"]["app-" + slug] = {
                "environment": {"MB_SITE_URL": f"https://{slug}.example.org"}, "depends_on": {}}
        return project

    def test_all_routes_private_keys_and_setup_isolation(self):
        result = attach(self.project(), ("ask", "sync", "brief", "portals"))
        services = result["services"]
        active = services["gateway"]["configs"][0]["source"]
        routes = result["configs"][active]["content"]
        self.assertNotIn("first", routes)
        self.assertNotIn("/api/workspaces", routes)
        self.assertIn("respond /api/rj-billing/usage 404", routes)
        self.assertIn("portal.beta.example.org", routes)
        self.assertNotIn("job-beta", routes)
        self.assertNotIn("ask-first", services)
        for name in ("view-beta", "ask-beta", "sync-beta", "job-beta", "pay-beta"):
            self.assertEqual(services[name]["networks"], ["web-beta"])
            self.assertNotIn("ports", services[name])
        for name in ("app-beta", "pay-beta", "ask-beta"):
            self.assertEqual(services[name]["environment"]["RJ_WORKSPACE_ID"], "beta")
            self.assertIn("RJ_BETA_BILLING_KEY", services[name]["environment"]["RJ_BILLING_KEY"])
        self.assertNotEqual(services["pay-first"]["volumes"], services["pay-beta"]["volumes"])
        self.assertNotEqual(services["pay-first"]["env_file"], services["pay-beta"]["env_file"])

    def test_billing_only_and_route_guard(self):
        result = attach(self.project())
        self.assertNotIn("ask-beta", result["services"])
        broken = self.project()
        broken["configs"]["old"]["content"] = ""
        with self.assertRaises(ValueError):
            attach(broken)
