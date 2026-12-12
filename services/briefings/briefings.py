"""Single-worker scheduled delivery of curated Metabase questions."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
import ssl
import time
from email.message import EmailMessage
from urllib.request import Request, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post(url, payload, headers=None):
    req = Request(url, data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", **(headers or {})})
    with build_opener(NoRedirect).open(req, timeout=60) as response:
        body = response.read(8_000_001)
        if len(body) > 8_000_000:
            raise ValueError("Use a smaller saved question")
        return body


def validate(jobs, env):
    seen = set()
    for job in jobs:
        if not re.fullmatch(r"[a-z0-9_-]+", job["id"]) or job["id"] in seen:
            raise ValueError("Each briefing needs a unique slug")
        seen.add(job["id"])
        ZoneInfo(job["zone"])
        if not (re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", job["time"]) and job["days"] and
                set(job["days"]) <= set(range(1, 8)) and type(job["card"]) is int and job["card"] > 0 and
                job["title"].strip() and not re.search(r"[\r\n]", job["title"])):
            raise ValueError("Check briefing schedule, title and saved question")
        if not job["destinations"]:
            raise ValueError("At least one destination is required")
        for dest in job["destinations"]:
            kind = dest["kind"]
            if kind == "email":
                if not re.fullmatch(r"[^\s@,<>]+@[^\s@,<>]+", dest["to"]):
                    raise ValueError("Invalid email address")
                for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
                    if not env.get(key):
                        raise ValueError("Configure SMTP")
            elif kind == "slack":
                if not re.fullmatch(r"https://hooks\.slack\.com/services/[A-Za-z0-9_/-]+", env[dest["webhookEnv"]]):
                    raise ValueError("Configure a Slack incoming webhook")
            elif kind == "whatsapp":
                if not (re.fullmatch(r"[1-9]\d{7,14}", dest["to"]) and re.fullmatch(r"[a-z0-9_]+", dest["template"])
                        and re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", dest["language"]) and env["WA_TOKEN"]
                        and env["WA_PHONE_ID"].isdigit() and re.fullmatch(r"v\d+\.\d+", env["WA_VERSION"])):
                    raise ValueError("Configure WhatsApp template and sender")
            else:
                raise ValueError("Invalid channel")


def summary(job, env):
    url = env["MB_URL"].rstrip("/") + "/api/card/" + str(job["card"]) + "/query"
    result = json.loads(post(url, {"parameters": []}, {"X-API-Key": env["MB_API_KEY"]}))
    if result.get("status") != "completed":
        raise ValueError("Saved question did not complete")
    data = result["data"]
    names = [c.get("display_name") or c["name"] for c in data["cols"]]
    lines = [" · ".join(f"{label} = {value if value is not None else '—'}"
                        for label, value in zip(names, row, strict=True)) for row in data["rows"][:5]]
    if not lines:
        lines = ["No rows for this period."]
    if len(data["rows"]) > 5 or data.get("rows_truncated"):
        lines.append("First five rows only.")
    return "\n".join([job["title"], *lines])[:2800]


def deliver(job, dest, text, env):
    if dest["kind"] == "email":
        message = EmailMessage()
        message["Subject"], message["To"], message["From"] = job["title"], dest["to"], env["SMTP_FROM"]
        message.set_content(text)
        with smtplib.SMTP_SSL(env["SMTP_HOST"], int(env.get("SMTP_PORT", 465)),
                              context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
            if smtp.send_message(message):
                raise RuntimeError("Mail refused")
    elif dest["kind"] == "slack":
        payload = {"text": job["title"], "unfurl_links": False, "unfurl_media": False,
                   "blocks": [{"type": "section", "text": {"type": "plain_text", "text": text}}]}
        if post(env[dest["webhookEnv"]], payload).strip() != b"ok":
            raise RuntimeError("Slack refused notification")
    else:
        value = " ".join(text.split())
        if len(value) > 800:
            value = value[:797] + "..."
        template = {"name": dest["template"], "language": {"code": dest["language"]},
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": value}]}]}
        url = f"https://graph.facebook.com/{env['WA_VERSION']}/{env['WA_PHONE_ID']}/messages"
        response = post(url, {"messaging_product": "whatsapp", "to": dest["to"], "type": "template",
                              "template": template}, {"Authorization": "Bearer " + env["WA_TOKEN"]})
        if not json.loads(response).get("messages", [{}])[0].get("id"):
            raise RuntimeError("WhatsApp refused notification")


def run(db, jobs, now, env):
    db.execute("CREATE TABLE IF NOT EXISTS delivery (slot TEXT PRIMARY KEY, attempts INTEGER, sent INTEGER, retry INTEGER)")
    failures = 0
    for job in jobs:
        local = now.astimezone(ZoneInfo(job["zone"]))
        if local.isoweekday() not in job["days"] or local.strftime("%H:%M") < job["time"]:
            continue
        text = None
        for dest in job["destinations"]:
            identity = dest.get("to") or dest["webhookEnv"]
            slot = json.dumps([job["id"], local.date().isoformat(), dest["kind"], identity])
            attempts, sent, retry = db.execute("SELECT attempts,sent,retry FROM delivery WHERE slot=?", (slot,)).fetchone() or (0, 0, 0)
            if sent or attempts >= 5 or retry > now.timestamp():
                continue
            try:
                if text is None:
                    text = summary(job, env)
                deliver(job, dest, text, env)
                sent = 1
            except Exception as error:
                failures += 1
                print(job["id"], dest["kind"], "delivery failed", type(error).__name__, flush=True)
            with db:
                db.execute("INSERT OR REPLACE INTO delivery VALUES(?,?,?,?)",
                           (slot, attempts + 1, sent, int(now.timestamp()) + 60 * 2**attempts))
    return failures


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Process all due deliveries once")
    parser.add_argument("--check", action="store_true", help="Validate settings without sending")
    args = parser.parse_args()
    jobs = json.loads(Path(os.environ.get("BRIEFINGS_FILE", "/config/jobs.json")).read_text())
    validate(jobs, os.environ)
    if args.check:
        return
    with sqlite3.connect(os.environ.get("BRIEFINGS_DB", "/data/briefings.db")) as db:
        while True:
            failures = run(db, jobs, dt.datetime.now(dt.timezone.utc), os.environ)
            if args.once:
                raise SystemExit(1 if failures else 0)
            time.sleep(30)


if __name__ == "__main__":
    main()
