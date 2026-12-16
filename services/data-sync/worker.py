"""One worker owns all imports, scheduled refreshes and their durable table mappings."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock, Thread
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server, WSGIRequestHandler

import business
from sources import LIMIT, Invalid, csv_data, fetch, file_rows, get_rows, sheet_source, upload


def connect():
    db = sqlite3.connect(os.environ.get("STATE_PATH", "/data/sync.sqlite"), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS imports
              (id INTEGER PRIMARY KEY, name TEXT, source TEXT, columns TEXT, total INTEGER,
               model INTEGER, updated INTEGER, interval INTEGER, due INTEGER, error TEXT)""")
    return db


def read(db, table):
    row = db.execute("SELECT * FROM imports WHERE id=?", (table,)).fetchone()
    if not row:
        raise Invalid("Choose an existing import.")
    return row


def save(db, name, source, rows, interval, existing=None):
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or interval not in (0, 3600, 86400):
        raise Invalid("Choose a table name and a supported refresh interval.")
    columns, count, content = csv_data(rows)
    if existing and json.loads(existing["columns"]) != columns:
        raise Invalid("Columns changed. Create a separate import or restore the original headers.")
    if existing:
        table, model = existing["id"], existing["model"]
        upload(existing["name"], content, table)
    else:
        table, model = upload(name.strip(), content)
    now = int(time.time())
    with db:
        db.execute("INSERT OR REPLACE INTO imports VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (table, name.strip(), json.dumps(source), json.dumps(columns), count, model, now, interval, now + interval, ""))
    return {"table": table, "model": model, "rows": count}


def refresh(db, row):
    source = json.loads(row["source"])
    if source["kind"] == "file":
        raise Invalid("Drop a new file to replace this import.")
    rows = (get_rows(source, os.environ) if source["kind"] == "sheets"
            else business.rows(source["kind"], os.environ))
    return save(db, row["name"], source, rows, row["interval"], row)


def scheduled(db):
    for row in db.execute("SELECT * FROM imports WHERE interval>0 AND due<=?", (time.time(),)).fetchall():
        try:
            refresh(db, row)
        except Exception as error:
            message = str(error) if isinstance(error, Invalid) else "Refresh failed. Check access and source settings."
            with db:
                db.execute("UPDATE imports SET error=?, due=? WHERE id=?", (message, int(time.time()) + 900, row["id"]))


def dispatch(db, path, query, content):
    if path == "/data-sync/api/list":
        items = []
        for row in db.execute("SELECT * FROM imports ORDER BY updated DESC"):
            item = {key: row[key] for key in ("id", "name", "total", "updated", "model", "interval", "error")}
            item["kind"] = json.loads(row["source"])["kind"]
            items.append(item)
        connectors = [{"kind": kind, "name": title, "ready": business.ready(kind, os.environ)}
                      for kind, (title, _) in business.PROVIDERS.items()]
        return {"items": items, "connectors": connectors}
    if path == "/data-sync/api/file":
        existing = read(db, query["id"]) if query.get("id") else None
        if existing and json.loads(existing["source"])["kind"] != "file":
            raise Invalid("Only file imports can be replaced by a file.")
        name = existing["name"] if existing else query["name"]
        return save(db, name, {"kind": "file"}, file_rows(query["ext"], content), 0, existing)
    data = json.loads(content)
    if path == "/data-sync/api/connect":
        kind = data["kind"]
        if not business.ready(kind, os.environ):
            raise Invalid("Configure this connector first.")
        for existing in db.execute("SELECT * FROM imports"):
            if json.loads(existing["source"])["kind"] == kind:
                return refresh(db, existing)
        return save(db, business.PROVIDERS[kind][0], {"kind": kind}, business.rows(kind, os.environ), 86400)
    if path == "/data-sync/api/sheets":
        source = sheet_source(data)
        return save(db, data["name"], source, get_rows(source, os.environ), data["interval"])
    row = read(db, data["id"])
    if path == "/data-sync/api/refresh":
        return refresh(db, row)
    if path == "/data-sync/api/schedule":
        interval = data["interval"]
        if interval not in (0, 3600, 86400) or json.loads(row["source"])["kind"] == "file":
            raise Invalid("Unsupported schedule.")
        with db:
            db.execute("UPDATE imports SET interval=?,due=? WHERE id=?", (interval, int(time.time()) + interval, row["id"]))
        return {"table": row["id"]}
    raise Invalid("Unknown action.")


lock = Lock()
assets = {"/data-sync": ("index.html", "text/html"), "/data-sync/": ("index.html", "text/html"),
          "/data-sync/app.js": ("app.js", "text/javascript"), "/data-sync/style.css": ("style.css", "text/css")}


def app(env, start):
    def reply(status, value, mime="application/json"):
        start(status, [("Content-Type", mime + "; charset=utf-8"), ("Cache-Control", "no-store"),
                       ("X-Content-Type-Options", "nosniff"),
                       ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")])
        return [value if isinstance(value, bytes) else json.dumps(value).encode()]

    path = env["PATH_INFO"]
    if env["REQUEST_METHOD"] == "GET" and path in assets:
        filename, mime = assets[path]
        return reply("200 OK", Path(__file__).with_name(filename).read_bytes(), mime)
    if (env["REQUEST_METHOD"] != "POST" or env.get("HTTP_ORIGIN") != os.environ["SYNC_ORIGIN"]
            or env.get("HTTP_X_RJ_SYNC") != "1"):
        return reply("403 Forbidden", {"error": "Use the configured data sync origin."})
    cookie = next((p.strip() for p in env.get("HTTP_COOKIE", "").split(";") if p.strip().startswith("metabase.SESSION=")), None)
    try:
        if not cookie:
            raise PermissionError()
        user, _ = fetch(os.environ["MB_URL"].rstrip("/") + "/api/user/current", {"Cookie": cookie})
        if json.loads(user).get("is_superuser") is not True:
            raise PermissionError()
    except Exception:
        return reply("403 Forbidden", {"error": "Sign in to Metabase as a workspace administrator."})
    try:
        length = int(env.get("CONTENT_LENGTH") or 0)
        if not 0 <= length <= LIMIT:
            raise Invalid("Maximum upload size is 12 MiB.")
        content = env["wsgi.input"].read(length)
        if len(content) != length:
            raise Invalid("The upload was interrupted. Send the complete file again.")
        query = {k: v[0] for k, v in parse_qs(env["QUERY_STRING"]).items()}
        with lock, closing(connect()) as db:
            result = dispatch(db, path, query, content)
        return reply("200 OK", result)
    except Invalid as error:
        return reply("400 Bad Request", {"error": str(error)})
    except HTTPError as error:
        return reply("502 Bad Gateway", {"error": f"Source or Metabase rejected the request (HTTP {error.code}). Check permissions and upload settings."})
    except Exception:
        return reply("400 Bad Request", {"error": "Import failed. Check the file, source settings and connection."})


def scheduler():
    while True:
        with lock, closing(connect()) as db:
            scheduled(db)
        time.sleep(60)


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    Thread(target=scheduler, daemon=True).start()
    with make_server("0.0.0.0", 8093, app, handler_class=QuietHandler) as server:
        server.serve_forever()
