"""Plan, publish and query a Git-managed metric through the RJ Metabase APIs."""

import argparse
import json
import os
from pathlib import Path

from .compiler import MetricError, Scope
from .publisher import Endpoint, Publisher
from .yaml_input import MAX_BYTES, parse_metric


def configure(env):
    session, api_key = env.get("MB_SESSION"), env.get("MB_API_KEY")
    if bool(session) == bool(api_key):
        raise MetricError("Set exactly one of MB_SESSION and MB_API_KEY")
    mb = Endpoint(env["MB_URL"], {"X-Metabase-Session": session} if session else {"X-API-Key": api_key})
    scope = Scope(
        env["RJ_WORKSPACE"],
        int(env["RJ_DATABASE_ID"]),
        int(env["RJ_TABLE_ID"]),
        int(env["RJ_COLLECTION_ID"]),
    )
    if env["RJ_METRIC_ACL"] == "spicedb" and env.get("R22_TOKEN"):
        return Publisher(
            mb, scope, Endpoint(env["R22_URL"], {"Authorization": "Bearer " + env["R22_TOKEN"]})
        )
    if env["RJ_METRIC_ACL"] == "metabase" and not (env.get("R22_URL") or env.get("R22_TOKEN")):
        return Publisher(mb, scope)
    raise MetricError("Choose metabase or configure spicedb with R22_URL and R22_TOKEN")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("query").add_argument("name")
    commands.add_parser("plan").add_argument("file", type=Path)
    apply = commands.add_parser("apply")
    apply.add_argument("file", type=Path)
    apply.add_argument("--approve", required=True)
    args = parser.parse_args()
    try:
        client = configure(os.environ)
        if args.action == "query":
            result = client.query(args.name)
        else:
            with args.file.open("rb") as source:
                metric = parse_metric(source.read(MAX_BYTES + 1).decode("utf-8"))
            if args.action == "plan":
                result = client.plan(metric)
            else:
                result = client.apply(metric, args.approve, Path(os.environ["RJ_METRICS_STATE"]))
        print(json.dumps(result))
    except MetricError as exc:
        parser.error(str(exc))
    except (KeyError, ValueError, TypeError, OSError, IndexError):
        parser.error("Check deployment settings, input file and API response schema")


if __name__ == "__main__":
    main()
