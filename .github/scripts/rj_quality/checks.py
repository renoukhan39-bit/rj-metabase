"""Fail closed on missing, skipped or failing service tests."""

import argparse
import re
import subprocess
import sys
import unittest


def python_tests(directory):
    suite = unittest.defaultTestLoader.discover(directory)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.testsRun or result.skipped or not result.wasSuccessful():
        raise SystemExit(f"{directory} must run at least one test, with no failures or skips")


def complete_tap(output):
    return all(re.search(rf"^# {field} {value}$", output, re.M)
               for field, value in (("pass", "[1-9][0-9]*"), ("fail", "0"), ("skipped", "0"), ("todo", "0")))


def node_tests(paths):
    run = subprocess.run(["node", "--test", "--test-reporter=tap", *paths],
                         stdout=subprocess.PIPE, text=True)
    print(run.stdout, end="")
    if run.returncode or not complete_tap(run.stdout):
        raise SystemExit("Node tests must pass with no skipped, pending or empty suites")


def overlay():
    """Exercise the real workspace renderer with the billing and optional service overlay."""
    sys.path[:0] = ["deploy/workspaces", "services/rj-billing"]
    from compose import render
    from workspaces import attach

    def project(mode, restored):
        inv = {"domain": "example.invalid", "workspaces": {"acme": mode, "northwind": "live"}}
        if restored:
            inv["restored_databases"] = {"acme": "metabase_restore_0123456789abcdef"}
        return attach(render(inv), ("ask", "sync", "brief", "portals"))

    baseline = project("live", False)["services"]
    for mode in ("setup", "live"):
        for restored in (False, True):
            config = project(mode, restored)
            services = config["services"]
            gateway = services["gateway"]
            routes = config["configs"][gateway["configs"][0]["source"]]["content"]
            for key, service in baseline.items():
                if key.endswith("-northwind"):
                    assert service == services[key], f"Changed unrelated service {key}"
            assert ("acme.example.invalid" in routes) == (mode == "live")
            assert "northwind.example.invalid" in routes
            assert "/api/workspaces" not in routes
            for tenant in ("acme", "northwind"):
                live = tenant == "northwind" or mode == "live"
                assert ("web-" + tenant in gateway["networks"]) == live
                assert "private-" + tenant not in gateway["networks"]
                for prefix in ("pay", "view", "ask", "job", "sync"):
                    name = prefix + "-" + tenant
                    assert (name in services) == (live or prefix == "pay")
                    if name in services:
                        assert services[name]["networks"] == ["web-" + tenant]
                        assert "ports" not in services[name]
            for field in ("MB_DB_PASS", "MB_ENCRYPTION_SECRET_KEY", "RJ_BILLING_KEY"):
                assert services["app-acme"]["environment"][field] != services["app-northwind"]["environment"][field]
    print("Verified separate routes, secrets and networks across four workspace states")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["python", "node", "overlay"])
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if not __debug__:
        sys.exit("Run with assertions enabled")
    if args.kind == "python" and len(args.paths) == 1:
        python_tests(args.paths[0])
    elif args.kind == "node" and args.paths:
        node_tests(args.paths)
    elif args.kind == "overlay" and not args.paths:
        overlay()
    else:
        parser.error("Supply a Python suite directory or explicit Node test files")
