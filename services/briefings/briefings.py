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
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigurationError(ValueError):
    """Only safe, operator-facing messages belong in this exception."""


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


def validate_metabase(env):
    url = env.get("MB_URL", "")
    try:
        base = urlsplit(url)
        valid = (base.scheme in ("http", "https") and base.hostname and base.port != 0
                 and not base.netloc.endswith(":") and base.username is None
                 and not re.search(r"[\s\x00-\x1f\x7f\\?#]", url))
    except ValueError:
        valid = False
    if not valid:
        raise ConfigurationError("Set MB_URL to an HTTP(S) base URL without credentials, query or fragment")
    if not re.fullmatch(r"[!-~]+", env.get("MB_API_KEY", "")):
        raise ConfigurationError("Set MB_API_KEY to a nonempty Metabase API key without whitespace")


def validate_destination(dest, env):
    kind = dest.get("kind")
    if kind == "email":
        if not re.fullmatch(r"[^\s@,<>]+@[^\s@,<>]+", dest.get("to", "")):
            raise ConfigurationError("Invalid email address")
        for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
            if not env.get(key, "").strip():
                raise ConfigurationError(f"Set {key} for email")
        port = env.get("SMTP_PORT", "465")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ConfigurationError("SMTP_PORT must be between 1 and 65535")
        if re.search(r"[\r\n]", env["SMTP_FROM"]):
            raise ConfigurationError("Invalid SMTP_FROM")
    elif kind == "slack":
        name = dest.get("webhookEnv", "")
        if not name or not re.fullmatch(r"https://hooks\.slack\.com/services/[A-Za-z0-9_/-]+", env.get(name, "")):
            raise ConfigurationError("Configure a Slack incoming webhook")
    elif kind == "whatsapp":
        if not (re.fullmatch(r"[1-9][0-9]{7,14}", dest.get("to", ""))
                and re.fullmatch(r"[a-z0-9_]+", dest.get("template", ""))
                and re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", dest.get("language", ""))
                and re.fullmatch(r"[!-~]+", env.get("WA_TOKEN", ""))
                and re.fullmatch(r"[0-9]+", env.get("WA_PHONE_ID", ""))
                and re.fullmatch(r"v[0-9]+\.[0-9]+", env.get("WA_VERSION", ""))):
            raise ConfigurationError("Configure WhatsApp template and sender")
    else:
        raise ConfigurationError("Invalid channel")


def destination_id(dest):
    return dest["webhookEnv"] if dest["kind"] == "slack" else dest["to"]


def validate(jobs, env):
    validate_metabase(env)
    if not isinstance(jobs, list) or not jobs:
        raise ConfigurationError("Provide a nonempty list of briefing jobs")
    seen = set()
    for job in jobs:
        if not re.fullmatch(r"[a-z0-9_-]+", job.get("id", "")) or job["id"] in seen:
            raise ConfigurationError("Each briefing needs a unique slug")
        seen.add(job["id"])
        try:
            ZoneInfo(job.get("zone", ""))
        except (ValueError, TypeError, ZoneInfoNotFoundError):
            raise ConfigurationError("Use an IANA time zone for each briefing") from None
        days = job.get("days")
        if not (re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", job.get("time", ""))
                and isinstance(days, list) and days and all(type(d) is int and 1 <= d <= 7 for d in days)
                and type(job.get("card")) is int and job["card"] > 0
                and job.get("title", "").strip() and not re.search(r"[\r\n]", job["title"])):
            raise ConfigurationError("Check briefing schedule, title and saved question")
        if not isinstance(job.get("destinations"), list) or not job["destinations"]:
            raise ConfigurationError("At least one destination is required")
        destinations = set()
        for dest in job["destinations"]:
            validate_destination(dest, env)
            key = (dest["kind"], destination_id(dest))
            if key in destinations:
                raise ConfigurationError("Each destination must be unique within a briefing")
            destinations.add(key)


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
        query_failed = False
        for dest in job["destinations"]:
            slot = json.dumps([job["id"], local.date().isoformat(), dest["kind"], destination_id(dest)])
            attempts, sent, retry = db.execute(
                "SELECT attempts,sent,retry FROM delivery WHERE slot=?", (slot,)
            ).fetchone() or (0, 0, 0)
            if sent or attempts >= 5 or retry > now.timestamp():
                continue
            # All due destinations share one question result, including a failed query.
            if text is None and not query_failed:
                try:
                    text = summary(job, env)
                except Exception as error:
                    query_failed = True
                    print(job["id"], "query failed", type(error).__name__, flush=True)
            if query_failed:
                failures += 1
            else:
                try:
                    deliver(job, dest, text, env)
                    sent = 1
                except Exception as error:
                    failures += 1
                    print(job["id"], dest["kind"], "delivery failed", type(error).__name__, flush=True)
            with db:
                db.execute("INSERT OR REPLACE INTO delivery VALUES(?,?,?,?)",
                           (slot, attempts + 1, sent, int(now.timestamp()) + 60 * 2**attempts))
            if sent:
                print(job["id"], dest["kind"], "accepted", flush=True)
    return failures


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Process all due deliveries once")
    mode.add_argument("--check", action="store_true", help="Validate settings without querying or sending")
    args = parser.parse_args()
    try:
        jobs = json.loads(Path(os.environ.get("BRIEFINGS_FILE", "/config/jobs.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parser.error("BRIEFINGS_FILE must point to a readable UTF-8 JSON schedule")
    try:
        validate(jobs, os.environ)
    except ConfigurationError as error:
        parser.error(str(error))
    except (AttributeError, TypeError, ValueError, KeyError):
        # Avoid printing a traceback containing malformed job or credential values.
        parser.error("Invalid briefing job or destination. Check jobs.example.json")
    if args.check:
        print(f"Validated {len(jobs)} briefing job(s). No queries or deliveries attempted.")
        return
    with sqlite3.connect(os.environ.get("BRIEFINGS_DB", "/data/briefings.db")) as db:
        while True:
            failures = run(db, jobs, dt.datetime.now(dt.timezone.utc), os.environ)
            if args.once:
                raise SystemExit(1 if failures else 0)
            time.sleep(30)


if __name__ == "__main__":
    main()
