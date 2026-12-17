"""Narrow checks for known gaps in the branding and alert suites."""

from html.parser import HTMLParser
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from plan import REQUIRED


class InviteLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.upstream = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            url = urlsplit(dict(attrs).get("href") or "")
            if url.hostname in ("www.metabase.com", "metabase.com") and url.path.startswith("/docs/"):
                self.upstream.append(url.path)


def check_branding(invite, settings):
    # Limit this to ordinary help links. Premium support, cloud onboarding and
    # legal attributions have separate requirements.
    links = InviteLinks()
    links.feed(invite)
    links.close()
    if links.upstream or re.search(r"//(?:www\.)?metabase\.com/learn(?:/|[?#])", settings, re.I):
        raise ValueError("W1 — route setup invitations and Learn links through the RJ help policy")


def check_rollback(changelog):
    # Detect the original unsafe sequence. This cannot certify a replacement
    # migration. Also test downgrade and re-upgrade with populated databases.
    for item in changelog["databaseChangeLog"]:
        change = item.get("changeSet", {})
        if change.get("id") != "m9t3qp":
            continue
        steps = change.get("rollback")
        if not steps:
            raise ValueError("R1 — document and test a rollback for saved percentage alerts")
        if isinstance(steps, dict):
            steps = [steps]
        if isinstance(steps, list) and steps and isinstance(steps[0], dict):
            drop = steps[0].get("dropColumn", {})
            if drop.get("tableName") == "notification_card" and drop.get("columnName") == "change_bps":
                raise ValueError("R1 — protect saved percentage alerts before dropping change_bps")
        return
    raise ValueError("The alert migration changed. Update the downgrade regression test with it.")


if __name__ == "__main__":
    suites = sys.argv[1].split()
    try:
        if "branding" in suites:
            check_branding(
                Path("src/metabase/channel/email/new_user_invite.hbs").read_text(),
                Path("frontend/src/metabase/selectors/settings.ts").read_text(),
            )
        if "alerts" in suites:
            import yaml

            path = next(p for p in REQUIRED["alerts"] if p.endswith(".yaml"))
            check_rollback(yaml.safe_load(Path(path).read_text()))
    except ValueError as error:
        sys.exit(str(error))
