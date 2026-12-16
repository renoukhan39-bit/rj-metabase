"""Render one Docker Compose project for a set of isolated RJ Metabase workspaces."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESTORE_NAME = re.compile(r"metabase_restore_[a-f0-9]{16}")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate inventory key: {key}")
        result[key] = value
    return result


def render(inventory):
    if not isinstance(inventory, dict) or set(inventory) - {"restored_databases"} != {"domain", "workspaces"}:
        raise ValueError("inventory must contain domain and workspaces")
    domain = inventory["domain"]
    if not isinstance(domain, str) or not all(DNS_LABEL.fullmatch(p) for p in domain.split(".")):
        raise ValueError("domain must be a lowercase DNS name")
    workspaces = inventory["workspaces"]
    if not isinstance(workspaces, dict) or not workspaces:
        raise ValueError("workspaces must map at least one workspace ID to setup or live")
    restored = inventory.get("restored_databases", {})
    if not isinstance(restored, dict) or not restored.keys() <= workspaces.keys():
        raise ValueError("restored_databases must map existing workspace IDs to recovery databases")
    if any(not isinstance(name, str) or not RESTORE_NAME.fullmatch(name) for name in restored.values()):
        raise ValueError("expected a recovery database name returned by admin.py restore")

    gateway = {
        "image": "caddy:2-alpine",
        "restart": "unless-stopped",
        "ports": ["80:80", "443:443"],
        "networks": ["ingress"],
        "volumes": ["certificates:/data", "caddy-config:/config"],
    }
    project = {
        "name": "rj-workspaces",
        "services": {"gateway": gateway},
        "networks": {"ingress": {}},
        "volumes": {"certificates": {}, "caddy-config": {}},
    }
    routes = [":80 {\n\trespond 404\n}"]
    for workspace, mode in sorted(workspaces.items()):
        if not isinstance(workspace, str) or not DNS_LABEL.fullmatch(workspace) or len("app-" + workspace) > 63:
            raise ValueError(f"invalid workspace ID: {workspace!r} (use a DNS label of at most 59 characters)")
        if mode not in ("setup", "live"):
            raise ValueError(f"{workspace}: expected setup or live")
        host = f"{workspace}.{domain}"
        if len(host) > 253:
            raise ValueError(f"hostname is too long: {host}")

        app = f"app-{workspace}"
        database = f"db-{workspace}"
        private_net = f"private-{workspace}"
        app_net = f"web-{workspace}"
        data = f"data-{workspace}"
        prefix = "RJ_" + workspace.upper().replace("-", "_")
        password = "${" + prefix + "_DB_PASSWORD:?set the workspace database password}"
        key = "${" + prefix + "_ENCRYPTION_KEY:?set the workspace encryption key}"

        project["networks"][private_net] = {"internal": True}
        project["networks"][app_net] = {}
        project["volumes"][data] = {}
        project["services"][database] = {
            "image": "postgres:16-alpine",
            "restart": "unless-stopped",
            "environment": {
                "POSTGRES_DB": "metabase", "POSTGRES_USER": "metabase", "POSTGRES_PASSWORD": password,
            },
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "metabase", "-d", "metabase"],
                "interval": "5s", "timeout": "3s", "retries": 30,
            },
            "networks": [private_net],
            "volumes": [f"{data}:/var/lib/postgresql/data"],
        }
        service = {
            "image": "${RJ_METABASE_IMAGE:-rj-metabase:local}",
            "restart": "unless-stopped",
            "depends_on": {database: {"condition": "service_healthy"}},
            "environment": {
                "MB_DB_TYPE": "postgres", "MB_DB_HOST": database, "MB_DB_PORT": "5432",
                "MB_DB_DBNAME": restored.get(workspace, "metabase"), "MB_DB_USER": "metabase", "MB_DB_PASS": password,
                "MB_ENCRYPTION_SECRET_KEY": key, "MB_SITE_URL": f"https://{host}",
                "MB_JETTY_HOST": "0.0.0.0", "MB_JETTY_PORT": "8080",
                "MB_ANON_TRACKING_ENABLED": "false", "MB_CHECK_FOR_UPDATES": "false",
            },
            "networks": [app_net, private_net],
        }
        project["services"][app] = service
        if mode == "setup":
            service["ports"] = [{"target": 8080, "host_ip": "127.0.0.1"}]
        else:
            gateway["networks"].append(app_net)
            routes.append(
                f"{host} {{\n"
                "\t@setup path /api/setup /api/setup/*\n"
                "\trespond @setup 403\n"
                f"\treverse_proxy {app}:8080\n"
                "}"
            )
    # A hostname edit must also recreate the gateway when its networks stay the same.
    contents = "\n\n".join(routes) + "\n"
    config_id = "routes-" + hashlib.sha256(contents.encode()).hexdigest()[:16]
    project["configs"] = {config_id: {"content": contents}}
    gateway["configs"] = [{"source": config_id, "target": "/etc/caddy/Caddyfile"}]
    return project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    args = parser.parse_args()
    try:
        inventory = json.loads(args.inventory.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
        project = render(inventory)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    json.dump(project, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
