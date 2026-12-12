"""Check a resolved workspace deployment and back up or stage one application database."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess

from compose import DNS_LABEL, RESTORE_NAME


def check(project):
    """Check actual Compose values, including overrides supplied by the invoking shell."""
    services = project["services"]
    apps = {}
    seen = set()
    for name, service in services.items():
        if not name.startswith("app-"):
            continue
        workspace = name[4:]
        if not DNS_LABEL.fullmatch(workspace) or len(workspace) > 59:
            raise ValueError("invalid workspace name")
        db = "db-" + workspace
        env = service["environment"]
        if env["MB_DB_HOST"] != db or env["MB_DB_PASS"] != services[db]["environment"]["POSTGRES_PASSWORD"]:
            raise ValueError(f"{workspace}: check the workspace database host and password")
        database = env["MB_DB_DBNAME"]
        if database != "metabase" and not RESTORE_NAME.fullmatch(database):
            raise ValueError(f"{workspace}: unexpected application database")
        for field in ("MB_DB_PASS", "MB_ENCRYPTION_SECRET_KEY"):
            value = env[field]
            if not isinstance(value, str) or not value.strip() or value.startswith("${"):
                raise ValueError(f"{workspace}: missing or unresolved {field}")
            if value in seen:
                raise ValueError(f"{workspace}: reused {field}. Set distinct passwords and encryption keys")
            seen.add(value)
        apps[workspace] = service
    if not apps:
        raise ValueError("no workspace applications in the Compose project")
    return apps


def archive_tag(stream, workspace, key):
    """Bind a native pg_dump archive to this workspace and its separately stored encryption key."""
    tag = hmac.new(key.encode(), b"rj-workspace-backup-v1\0" + workspace.encode() + b"\0", "sha256")
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        tag.update(chunk)
    return tag.hexdigest()


def backup(compose, workspace, env, directory):
    database = env["MB_DB_DBNAME"]
    # A pending configuration change must not label an old database with a new key. The running
    # container returns only a digest. No secret is passed as a command argument or logged.
    identity = r'printf "%s\n%s" "$MB_DB_DBNAME" "$MB_ENCRYPTION_SECRET_KEY" | sha256sum'
    actual = subprocess.run(compose + ["exec", "-T", "app-" + workspace, "sh", "-c", identity],
                            check=True, stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    expected = hashlib.sha256((database + "\n" + env["MB_ENCRYPTION_SECRET_KEY"]).encode()).hexdigest()
    if not hmac.compare_digest(actual.stdout.partition(" ")[0], expected):
        raise ValueError("the running application does not match this configuration")
    directory.mkdir(mode=0o700)
    cmd = compose + ["exec", "-T", "db-" + workspace, "pg_dump", "-U", "metabase", "--format=custom",
                     "--no-password", "--dbname", database]
    with (directory / "metabase.dump").open("xb") as output:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=output, check=True)
    # Write the manifest last. An interrupted backup cannot be mistaken for a completed one.
    with (directory / "metabase.dump").open("rb") as archive:
        if archive.read(5) != b"PGDMP":
            raise ValueError("expected a PostgreSQL custom archive")
        archive.seek(0)
        tag = archive_tag(archive, workspace, env["MB_ENCRYPTION_SECRET_KEY"])
    with (directory / "manifest.json").open("x", encoding="utf-8") as output:
        json.dump({"version": 1, "workspace": workspace, "hmac_sha256": tag}, output)


def restore(compose, workspace, env, directory):
    """Only create a new database. The operator selects it separately after a successful restore."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["version"] != 1 or manifest["workspace"] != workspace:
        raise ValueError("this backup does not belong to the requested workspace or version")
    with (directory / "metabase.dump").open("rb", buffering=0) as archive:
        tag = archive_tag(archive, workspace, env["MB_ENCRYPTION_SECRET_KEY"])
        if not hmac.compare_digest(manifest["hmac_sha256"], tag):
            raise ValueError("backup verification failed. Check the archive and original workspace key")
        archive.seek(0)
        database = "metabase_restore_" + secrets.token_hex(8)
        command = compose + ["exec", "-T", "db-" + workspace]
        subprocess.run(command + ["createdb", "-U", "metabase", "--no-password", "-T", "template0", database],
                       check=True, stdin=subprocess.DEVNULL)
        try:
            subprocess.run(command + ["pg_restore", "-U", "metabase", "--no-password", "--no-owner",
                                      "--no-privileges", "--single-transaction", "--dbname", database],
                           check=True, stdin=archive)
        except (OSError, subprocess.CalledProcessError) as error:
            raise ValueError(f"restore failed in {database}. Leave it unselected and inspect it privately") from error
    return database


def administer(compose, action, workspace=None, directory=None):
    # Resolved Compose JSON contains secrets. Never print it or write it to the deployment directory.
    config = subprocess.run(compose + ["config", "--format", "json"], check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    project = json.loads(config.stdout)
    apps = check(project)
    if action == "check":
        return f"Checked {len(apps)} workspace(s)"
    if workspace not in apps:
        raise ValueError("unknown workspace")
    app = apps[workspace]
    if action == "backup":
        backup(compose, workspace, app["environment"], directory)
        return f"Backed up {workspace}"
    if action != "restore":
        raise ValueError("unknown operation")
    if ("web-" + workspace in project["services"]["gateway"]["networks"] or
            not any(p.get("host_ip") == "127.0.0.1" for p in app.get("ports", []))):
        raise ValueError(f"{workspace}: change to setup mode and apply the inventory before restoring")
    return restore(compose, workspace, app["environment"], directory)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-f", "--file", required=True)
    parser.add_argument("--env-file")
    parser.add_argument("-p", "--project-name")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="verify resolved credentials and database assignments")
    for action in ("backup", "restore"):
        command = actions.add_parser(action)
        command.add_argument("workspace")
        command.add_argument("directory", type=Path)
    args = parser.parse_args()
    compose = ["docker", "compose", "-f", args.file]
    if args.env_file:
        compose.extend(["--env-file", args.env_file])
    if args.project_name:
        compose.extend(["-p", args.project_name])
    try:
        print(administer(compose, args.action, getattr(args, "workspace", None), getattr(args, "directory", None)))
    except FileExistsError:
        parser.error("the backup path already exists. Choose a new directory")
    except (OSError, subprocess.CalledProcessError):
        parser.error("workspace operation failed. Check Compose, the secret file, services and paths")
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError, UnicodeError):
        parser.error("invalid workspace configuration or backup metadata")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
