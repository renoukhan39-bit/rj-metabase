"""Plan the RJ gate from Git objects. Never interpret PR text as a command."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

# Each first path is unique to its feature. Check both sides so a deletion cannot
# silently switch off a suite. Shared app files never indicate feature presence.
SETTINGS = "frontend/src/metabase/admin/settings/components/SettingsPages/"
XRAYS = "frontend/src/metabase/dashboard/containers/AutomaticDashboardApp/"
ALERTS = "frontend/src/metabase/notifications/"
SYNC = "services/data-sync/"
REQUIRED = {
    "branding": ("bin/verify-rj-branding", "docker-compose.domain.yml",
                 SETTINGS + "ClientBrandingSettingsPage.tsx", SETTINGS + "ClientBrandingSettingsPage.unit.spec.tsx",
                 SETTINGS + "read-brand-logo.unit.spec.ts", "test/metabase/appearance/settings_test.clj"),
    "workspaces": ("deploy/workspaces/compose.py", "deploy/workspaces/admin.py", "deploy/workspaces/smoke.sh",
                   "deploy/workspaces/test_admin.py", "deploy/workspaces/test_compose.py"),
    "billing": ("services/rj-billing/server.js", "services/rj-billing/server.test.js",
                "services/rj-billing/test_workspaces.py", "services/rj-billing/live.py",
                "services/rj-billing/postgres_live.py", "services/rj-billing/workspaces.py",
                "src/metabase/rj_billing/core.clj", "docker-compose.billing.yml"),
    "packs": ("resources/automagic_dashboards/table/TransactionTable/RetailSales.yaml",
              XRAYS + "AutomaticDashboardApp.unit.spec.tsx", "test/metabase/xrays/api/automagic_dashboards_test.clj"),
    "portals": ("deploy/client-portals/server.mjs", "deploy/client-portals/test/portal.test.mjs",
                "deploy/client-portals/test/live_metabase.py", "docker-compose.portals.yml"),
    "alerts": (ALERTS + "period-change.ts", ALERTS + "period-change.unit.spec.ts",
               ALERTS + "modals/CreateOrEditQuestionAlertModal/CreateOrEditQuestionAlertModal.unit.spec.tsx",
               "test/metabase/notification/api/notification_test.clj",
               "test/metabase/notification/payload/impl/card_test.clj",
               "resources/migrations/2026/20261210_notification_card_change_bps.yaml"),
    "ask": ("services/ask-ai/server.mjs", "services/ask-ai/test.mjs", "services/ask-ai/live.mjs",
            "docker-compose.ask-ai.yml"),
    "briefings": ("services/briefings/briefings.py", "services/briefings/test_briefings.py",
                  "services/briefings/test_delivery.py", "docker-compose.briefings.yml"),
    "sync": (SYNC + "worker.py", SYNC + "test_sync.py", SYNC + "browser.py", SYNC + "live.py",
             "docker-compose.data-sync.yml"),
    "connectors": (SYNC + "business.py", SYNC + "test_business.py", SYNC + "test_business_live.py"),
}
ISSUES = {2: "branding", 3: "workspaces", 4: "billing", 8: "packs", 10: "portals",
          12: "alerts", 15: "ask", 17: "briefings", 19: "sync", 21: "connectors"}
WORKFLOWS = {
    "branding": "rj-branding", "workspaces": "rj-workspaces", "billing": "rj-billing",
    "packs": "dashboard-packs", "portals": "client-portals", "alerts": "money-alerts",
    "ask": "ask-ai", "briefings": "briefings", "sync": "data-sync", "connectors": "business-connectors",
}


def evidence(body):
    # Ignore the template prompts and examples in HTML comments or fenced blocks.
    visible = re.sub(r"<!--.*?(?:-->|\Z)|~~~.*?(?:~~~|\Z)|`{3}.*?(?:`{3}|\Z)", "", body or "", flags=re.S)
    links = re.findall(
        r"(?im)^\s*(?:[-*]\s*)?(closes?|fix(?:es)?|resolves?|refs?)\s+"
        r"(?:#|https://github\.com/renoukhan39-bit/rj-metabase/issues/)([1-9]\d{0,8})\b", visible)
    if not links:
        raise ValueError("Link the RJ issue on a separate line, e.g. Closes #8 or Refs #1 for tracker maintenance.")
    if any(n == "1" and not verb.lower().startswith("ref") for verb, n in links):
        raise ValueError("Keep the master tracker open. Use Refs #1.")
    results = re.search(r"(?im)^###\s+Test evidence\s*$([\s\S]*?)(?=^#{1,6} |\Z)", visible)
    if not results or not re.search(
            r"(?im)^[-*] +PASS +`[^`\s<>][^`\r\n]*` +(?:—|-) +\S.{3,}$", results[1]):
        raise ValueError("Under ### Test evidence include a real result, e.g. - PASS `python3 -m unittest` — 8 passed")
    return {int(n) for verb, n in links if not verb.lower().startswith("ref")}


def select(current, changed, closing, full=False):
    known = current | changed
    suites = {key for key, paths in REQUIRED.items()
              if paths[0] in known or f".github/workflows/ci-{WORKFLOWS[key]}.yml" in known}
    suites.update(ISSUES[n] for n in closing if n in ISSUES)
    if "ask" in suites:
        suites.add("billing")
    if "connectors" in suites:
        suites.add("sync")
    missing = [path for key in sorted(suites) for path in REQUIRED[key] if path not in current]
    if missing:
        raise ValueError("Missing implementation, dependency or regression suite. Restore or update the gate for "
                         + ", ".join(missing))
    if not full and changed and all(p.endswith((".md", ".mdx")) for p in changed) and not closing:
        return []
    return ["app", *sorted(suites)]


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
    closing = evidence(args.body.read_text()) if args.body else set()
    full = not base
    if args.ci:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        kind = os.environ["GITHUB_EVENT_NAME"]
        full = kind != "pull_request"
        if kind == "pull_request":
            pr = event["pull_request"]
            base = pr["base"]["sha"]
            closing = evidence(pr.get("body"))
        elif kind == "merge_group":
            base = event["merge_group"]["base_sha"]
    current = files("ls-files", "--cached") - files("ls-files", "--deleted")
    changed = files("diff", "--no-renames", "--name-only", base) if base else set()
    suites = select(current, changed, closing, full)
    for key in suites:
        for path in REQUIRED.get(key, ()):
            if not Path(path).is_file() or not Path(path).stat().st_size:
                raise ValueError(f"Empty or unavailable required file {path}")
    plan = " ".join(suites)
    print(plan or "Markdown only")
    if args.ci:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"suites={plan}", file=output)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"### RJ quality gate\n\nRevision `{os.environ['GITHUB_SHA']}`\n", file=summary)
            print("Planned suites — " + (plan or "Markdown only, no runtime changes"), file=summary)
            print("\nSee the individual steps for results. Provider fixtures do not verify live accounts.", file=summary)


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        sys.exit(str(error))
