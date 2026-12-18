"""Plan the RJ gate from Git objects. Never interpret PR text as a command."""

import argparse
import json
import os
import re
from pathlib import Path
import subprocess
import sys

from evidence import evidence

# Each first path is unique to its feature. Check both sides so a deletion cannot
# silently switch off a suite. Shared app files never indicate feature presence.
SETTINGS = "frontend/src/metabase/admin/settings/components/SettingsPages/"
XRAYS = "frontend/src/metabase/dashboard/containers/AutomaticDashboardApp/"
ALERTS = "frontend/src/metabase/notifications/"
SYNC = "services/data-sync/"
GATE = Path(".github/scripts/rj_quality")
PRODUCT_ROOTS = ("src/", "frontend/src/", "enterprise/", "modules/", "services/", "deploy/", "resources/")
REQUIRED = {
    "branding": (
        "bin/verify-rj-branding",
        "docker-compose.domain.yml",
        SETTINGS + "ClientBrandingSettingsPage.tsx",
        SETTINGS + "ClientBrandingSettingsPage.unit.spec.tsx",
        SETTINGS + "read-brand-logo.unit.spec.ts",
        "frontend/src/metabase/common/hooks/use-help-link.unit.spec.ts",
        "frontend/src/metabase/selectors/selectors.unit.spec.ts",
        "test/metabase/appearance/settings_test.clj",
        "frontend/src/metabase/home/components/Onboarding/tests/common.unit.spec.tsx",
        "frontend/src/metabase/dashboard/components/ParameterLinkedFilters/ParameterLinkedFilters.unit.spec.tsx",
        "test/metabase/channel/template/handlebars_test.clj",
    ),
    "workspaces": (
        "deploy/workspaces/compose.py",
        "deploy/workspaces/admin.py",
        "deploy/workspaces/smoke.sh",
        "deploy/workspaces/test_admin.py",
        "deploy/workspaces/test_compose.py",
    ),
    "billing": (
        "services/rj-billing/server.js",
        "services/rj-billing/server.test.js",
        "services/rj-billing/test_workspaces.py",
        "services/rj-billing/live.py",
        "services/rj-billing/postgres_live.py",
        "services/rj-billing/workspaces.py",
        "src/metabase/rj_billing/core.clj",
        "docker-compose.billing.yml",
    ),
    "packs": (
        "resources/automagic_dashboards/table/TransactionTable/RetailSales.yaml",
        XRAYS + "AutomaticDashboardApp.unit.spec.tsx",
        "test/metabase/xrays/api/automagic_dashboards_test.clj",
    ),
    "portals": (
        "deploy/client-portals/server.mjs",
        "deploy/client-portals/test/portal.test.mjs",
        "deploy/client-portals/test/live_metabase.py",
        "docker-compose.portals.yml",
    ),
    "alerts": (
        ALERTS + "period-change.ts",
        ALERTS + "period-change.unit.spec.ts",
        ALERTS + "modals/CreateOrEditQuestionAlertModal/CreateOrEditQuestionAlertModal.unit.spec.tsx",
        "test/metabase/app_db/schema_migrations_test.clj",
        "test/metabase/notification/api/notification_test.clj",
        "test/metabase/notification/payload/impl/card_test.clj",
        "resources/migrations/2026/20261210_notification_card_change_bps.yaml",
    ),
    "ask": (
        "services/ask-ai/server.mjs",
        "services/ask-ai/test.mjs",
        "services/ask-ai/live.mjs",
        "docker-compose.ask-ai.yml",
    ),
    "briefings": (
        "services/briefings/briefings.py",
        "services/briefings/test_briefings.py",
        "services/briefings/test_delivery.py",
        "docker-compose.briefings.yml",
    ),
    "sync": (
        SYNC + "worker.py",
        SYNC + "test_sync.py",
        SYNC + "browser.py",
        SYNC + "live.py",
        "test/metabase/upload/parsing_test.clj",
        "docker-compose.data-sync.yml",
    ),
    "connectors": (SYNC + "business.py", SYNC + "test_business.py", SYNC + "test_business_live.py"),
}
ISSUES = {
    2: "branding",
    3: "workspaces",
    4: "billing",
    8: "packs",
    10: "portals",
    12: "alerts",
    15: "ask",
    17: "briefings",
    19: "sync",
    21: "connectors",
}
WORKFLOWS = {
    "branding": "rj-branding",
    "workspaces": "rj-workspaces",
    "billing": "rj-billing",
    "packs": "dashboard-packs",
    "portals": "client-portals",
    "alerts": "money-alerts",
    "ask": "ask-ai",
    "briefings": "briefings",
    "sync": "data-sync",
    "connectors": "business-connectors",
}


def select(current, changed, closing, full=False):
    known = current | changed
    suites = {
        key
        for key, paths in REQUIRED.items()
        if paths[0] in known or f".github/workflows/ci-{WORKFLOWS[key]}.yml" in known
    }
    suites.update(ISSUES[n] for n in closing if n in ISSUES)
    if "ask" in suites:
        suites.add("billing")
    if "connectors" in suites:
        suites.add("sync")
    missing = [path for key in sorted(suites) for path in REQUIRED[key] if path not in current]
    if missing:
        raise ValueError(
            "Missing implementation, dependency or regression suite. Restore or update the gate for "
            + ", ".join(missing)
        )
    if not full and changed and all(p.endswith((".md", ".mdx")) for p in changed) and not closing:
        return []
    return ["app", *sorted(suites)]


def regression_file(path):
    """Recognize the test files used by the installed feature runners."""
    name = Path(path).name
    return (
        name.startswith("test_")
        or ".spec." in name
        or ".test." in name
        or name.endswith("_test.clj")
        or name in {"test.mjs", "live.mjs", "live.py", "smoke.sh"}
    )


ADAPTERS = {
    "metrics": (
        "services/semantic-metrics/",
        ".github/scripts/rj_quality/test_semantic_metrics.py",
        ".github/workflows/ci-semantic-metrics.yml",
        "src/metabase/metrics/",
        "src/metabase/queries_rest/api/card.clj",
    ),
    "federation": (
        "services/federation/",
        ".github/scripts/rj_quality/test_federation.py",
        ".github/workflows/ci-federated-joins.yml",
        "modules/drivers/clickhouse/",
    ),
}


def adapters(changed, full=False):
    common = (
        "src/metabase/query_processor/",
        "src/metabase/permissions/",
        "Dockerfile.local",
        ".github/workflows/ci-rj-quality.yml",
        ".github/scripts/rj_quality/plan.py",
    )
    return [
        name
        for name, paths in ADAPTERS.items()
        if full or any(path.startswith(paths + common) for path in changed)
    ]


def native_tests(paths):
    """Select changed Jest modules and OSS namespaces beyond the fixed roadmap selection."""
    registered = {path for group in REQUIRED.values() for path in group}
    registered.add("frontend/src/metabase/admin/settings/components/widgets/SiteUrlWidget.unit.spec.tsx")
    for path in sorted(paths - registered):
        if path.startswith("frontend/src/") and path.endswith(
            (".unit.spec.tsx", ".unit.spec.ts", ".unit.spec.js", ".unit.spec.jsx")
        ):
            if not re.fullmatch(r"[a-zA-Z0-9_./@-]+", path):
                raise ValueError("Register the unusual Jest path explicitly.")
            yield "jest", path
        if path.startswith("test/metabase/") and path.endswith("_test.clj"):
            if not re.fullmatch(r"[a-zA-Z0-9_/]+[.]clj", path):
                raise ValueError("Register the unusual test namespace explicitly.")
            yield "clojure", path[5:-4].replace("/", ".").replace("_", "-")


def verify_scope(issue, closes, added, changed, current):
    """Check for a changed test the gate runs, including for features beyond the roadmap."""
    touched = changed & current
    covered = False
    for number, key in ISSUES.items():
        new = REQUIRED[key][0] in added
        if new and number != issue:
            raise ValueError(f"New {key} implementation must link issue #{number}.")
        if new or (closes and number == issue):
            if not any(regression_file(p) for p in set(REQUIRED[key]) & touched):
                raise ValueError(f"Include a regression test for #{issue} in the feature PR.")
            covered = True
    code = {p for p in changed if not p.endswith((".md", ".mdx"))}
    if closes and not code:
        raise ValueError(
            "Use a reference for documentation-only work. A feature closure requires code and a regression."
        )
    adapter_tests = {
        "services/bi-as-code/": {
            "services/bi-as-code/test_git.py",
            "services/bi-as-code/test_schema_gate.py",
            "services/bi-as-code/test_manifest.py",
        },
        "services/federation/": {
            ".github/scripts/rj_quality/test_federation.py",
            "services/federation/tests/test_join.py",
            "services/federation/tests/test_flight.py",
        },
        "services/semantic-metrics/": {
            ".github/scripts/rj_quality/test_semantic_metrics.py",
            "services/semantic-metrics/test_metrics.py",
            "services/semantic-metrics/test_publisher.py",
        },
    }
    for root, tests in adapter_tests.items():
        if any(path.startswith(root) for path in code):
            if not tests & touched:
                raise ValueError(f"Change an executed regression for {root}")
            covered = True
    if covered or not code or (not closes and not any(p.startswith(PRODUCT_ROOTS) for p in code)):
        return
    if issue == 1:
        raise ValueError(
            "Link the implementation issue for product changes. Reserve Refs #1 for maintenance."
        )
    # A fix may extend an existing suite. A new feature can also add its own
    # discovered unittest module or exercise the running app through smoke.py.
    installed = select(current, changed, set())
    if list(native_tests(touched)):
        return
    for key in installed:
        if any(regression_file(p) for p in set(REQUIRED.get(key, ())) & touched):
            return
    if str(GATE / "smoke.py") in touched or any(
        Path(p).parent == GATE and Path(p).match("test_*.py") and Path(p).stem.isidentifier()
        for p in touched
    ):
        return
    raise ValueError(
        f"Add a regression for #{issue} to a suite run by this gate. "
        "Extend smoke.py, add a test_*.py module in .github/scripts/rj_quality or register a suite."
    )


def files(*args):
    raw = subprocess.check_output(["git", *args, "-z"])
    return set(os.fsdecode(p) for p in raw.split(b"\0") if p)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="base commit or branch, e.g. origin/main")
    parser.add_argument("--body", type=Path, help="validate a local draft PR description")
    parser.add_argument("--ci", action="store_true", help="read the event and write GitHub Actions outputs")
    args = parser.parse_args()
    base = args.base
    body = args.body.read_text() if args.body else None
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() if args.body else None
    full = not base
    if args.ci:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        kind = os.environ["GITHUB_EVENT_NAME"]
        full = kind != "pull_request"
        if kind == "pull_request":
            pr = event["pull_request"]
            base = pr["base"]["sha"]
            head = pr["head"]["sha"]
            body = pr.get("body") or ""
        elif kind == "merge_group":
            base = event["merge_group"]["base_sha"]
    current = files("ls-files", "--cached") - files("ls-files", "--deleted")
    changed = files("diff", "--no-renames", "--name-only", base) if base else set()
    issue, closes = evidence(body, head) if body is not None else (None, False)
    if issue is not None:
        added = files("diff", "--no-renames", "--name-only", "--diff-filter=A", base or "HEAD")
        verify_scope(issue, closes, added, changed, current)
    suites = select(current, changed, {issue} if closes else set(), full)
    for key in suites:
        for path in REQUIRED.get(key, ()):
            if not Path(path).is_file() or not Path(path).stat().st_size:
                raise ValueError(f"Empty or unavailable required file {path}")
    plan = " ".join(suites)
    print(plan or "Markdown only")
    if args.ci:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"suites={plan}", file=output)
            print("adapters=" + " ".join(adapters(changed, full)), file=output)
            print(f"markdown={int(not suites)}", file=output)
            if issue is not None:
                print(f"issue={issue}", file=output)
                print(f"closes={int(closes)}", file=output)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"### RJ quality gate\n\nRevision `{os.environ['GITHUB_SHA']}`\n", file=summary)
            if issue is not None:
                print(f"Linked issue #{issue} · Tested head `{head}` · Base `{base}`\n", file=summary)
            print("Planned suites — " + (plan or "Markdown only, no runtime changes"), file=summary)
            print(
                "\nSee the individual steps for results. Provider fixtures do not verify live accounts.",
                file=summary,
            )


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(
                "::error::PR preflight failed. Check the issue, full head SHA, evidence, checklist and selected regressions."
            )
        sys.exit(str(error))
