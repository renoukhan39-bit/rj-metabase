"""Add billing and optional workspace services to the workspace Compose renderer's JSON output."""
import argparse
import hashlib
import json
import re
import sys


def attach(project, extras=()):
    services = project["services"]
    gateway = services["gateway"]
    old = gateway["configs"][0]["source"]
    routes = project["configs"].pop(old)["content"]
    apps = [name for name in services if name.startswith("app-")]
    if not apps:
        raise ValueError("Expected a workspace project")
    for app in apps:
        workspace = app[4:]
        service = services[app]
        origin = service["environment"]["MB_SITE_URL"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,58}", workspace) or not origin.startswith("https://" + workspace + "."):
            raise ValueError("Expected an isolated workspace and its canonical origin")
        prefix = "RJ_" + workspace.upper().replace("-", "_")
        network = "web-" + workspace
        live = network in gateway["networks"]
        app_url = "http://" + app + ":8080"

        def setting(name):
            return "${" + prefix + "_" + name + ":?set " + prefix + "_" + name + "}"

        def add(name, folder, env, volume=None, credentials=None):
            key = name + "-" + workspace
            child = {"build": {"context": folder}, "restart": "unless-stopped", "networks": [network],
                     "environment": env}
            if volume:
                project["volumes"][key] = {}
                child["volumes"] = [key + ":" + volume]
            if credentials:
                child["env_file"] = [setting(credentials)]
            services[key] = child
            return key

        identity = {"RJ_WORKSPACE_ID": workspace, "RJ_BILLING_KEY": setting("BILLING_KEY")}
        billing = add("pay", ".", {**identity, "RJ_METABASE_INTERNAL_URL": app_url, "RJ_BILLING_ORIGIN": origin,
                                  "RJ_BILLING_PORT": "8090", "RJ_BILLING_DATA_FILE": "/app/data/billing-state.json"},
                      "/app/data", "BILLING_ENV")
        services[billing]["build"]["dockerfile"] = "services/rj-billing/Dockerfile"
        services[billing]["healthcheck"] = {
            "test": ["CMD", "node", "-e", "fetch('http://127.0.0.1:8090/health').then(r=>process.exit(r.ok?0:1))"],
            "interval": "5s", "timeout": "3s", "retries": 10}
        service["depends_on"][billing] = {"condition": "service_healthy"}
        auth = {**identity, "RJ_BILLING_URL": "http://" + billing + ":8090"}
        service["environment"].update(auth)
        if not live:
            continue
        rules = ["respond /api/rj-billing/usage 404",
                 "@billing path /pricing /pricing.js /api/checkout /api/webhooks/stripe /api/webhooks/razorpay",
                 f"reverse_proxy @billing {billing}:8090"]
        if "ask" in extras:
            ask = add("ask", "./services/ask-ai", {**auth, "RJ_AI_ORIGIN": origin, "RJ_METABASE_URL": app_url},
                      credentials="AI_ENV")
            rules += ["@ask path /ask-ai /ask-ai/*", f"reverse_proxy @ask {ask}:8092"]
        if "sync" in extras:
            sync = add("sync", "./services/data-sync", {"SYNC_ORIGIN": origin, "MB_URL": app_url}, "/data", "SYNC_ENV")
            rules += ["@sync path /data-sync /data-sync/*", f"reverse_proxy @sync {sync}:8093"]
        if "brief" in extras:
            brief = add("job", "./services/briefings", {"MB_URL": app_url}, "/data", "BRIEFINGS_ENV")
            services[brief]["volumes"].append({"type": "bind", "source": setting("BRIEFINGS_FILE"),
                                               "target": "/config/jobs.json", "read_only": True,
                                               "bind": {"create_host_path": False}})
        if "portals" in extras:
            host = "portal." + origin.removeprefix("https://")
            if len(host) > 253:
                raise ValueError("Portal hostname is too long")
            secret = setting("EMBEDDING_KEY")
            service["environment"].update(MB_ENABLE_EMBEDDING_MODULAR="true", MB_EMBEDDING_SECRET_KEY=secret)
            portal = add("view", "./deploy/client-portals", {"RJ_PORTAL_ORIGIN": "https://" + host,
                         "RJ_METABASE_ORIGIN": origin, "MB_EMBEDDING_SECRET_KEY": secret})
            services[portal]["volumes"] = [{"type": "bind", "source": setting("PORTAL_CONFIG"),
                                             "target": "/config/portals.json", "read_only": True,
                                             "bind": {"create_host_path": False}}]
            routes += f"\n{host} {{\n\treverse_proxy {portal}:8090\n}}\n"
        fallback = f"\treverse_proxy {app}:8080\n"
        if routes.count(fallback) != 1:
            raise ValueError("Missing exact workspace route")
        routes = routes.replace(fallback, "".join("\t" + rule + "\n" for rule in rules) + fallback)
    key = "routes-" + hashlib.sha256(routes.encode()).hexdigest()[:16]
    project["configs"][key] = {"content": routes}
    gateway["configs"][0]["source"] = key
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="append", choices=["ask", "sync", "brief", "portals"], default=[])
    args = parser.parse_args()
    json.dump(attach(json.load(sys.stdin), args.enable), sys.stdout, indent=2)
    print()
