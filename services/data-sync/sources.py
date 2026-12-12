"""Convert tabular sources into the same bounded CSV format for Metabase uploads."""
import csv
import datetime
import io
import json
import os
import re
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

import openpyxl
import xlrd

LIMIT = 12 * 1024 * 1024
MAX_ROWS = 100000


class Invalid(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, headers, body=None):
    with build_opener(NoRedirect).open(Request(url, headers=headers, data=body), timeout=90) as response:
        content = response.read(LIMIT + 1)
        if len(content) > LIMIT:
            raise Invalid("The response is too large. Narrow the selected range.")
        return content, response.headers


def token(env):
    form = urlencode({"client_id": env["GOOGLE_CLIENT_ID"], "client_secret": env["GOOGLE_CLIENT_SECRET"],
                      "refresh_token": env["GOOGLE_REFRESH_TOKEN"], "grant_type": "refresh_token"})
    body, _ = fetch("https://oauth2.googleapis.com/token", {"Content-Type": "application/x-www-form-urlencoded"},
                    form.encode())
    return json.loads(body)["access_token"]


def sheet_source(data):
    sheet = data.get("spreadsheet", "").strip()
    if sheet.startswith("https://docs.google.com/spreadsheets/d/"):
        sheet = sheet.split("/")[5]
    area = data.get("range", "").strip()
    if not re.fullmatch("[a-zA-Z0-9_-]{10,180}", sheet) or not 1 <= len(area) <= 240:
        raise Invalid("Provide a Google spreadsheet ID or URL and an A1 range.")
    return {"kind": "sheets", "spreadsheet": sheet, "range": area}


def get_rows(source, env):
    url = ("https://sheets.googleapis.com/v4/spreadsheets/" + source["spreadsheet"] +
           "/values/" + quote(source["range"], safe="") + "?majorDimension=ROWS")
    content, _ = fetch(url, {"Authorization": "Bearer " + token(env)})
    return json.loads(content).get("values", [])


def file_rows(ext, content):
    stream = io.BytesIO(content)
    if ext == "csv":
        yield from csv.reader(io.TextIOWrapper(stream, encoding="utf-8-sig", newline=""), strict=True)
    elif ext == "xlsx":
        with ZipFile(stream) as archive:
            if len(archive.filelist) > 2000 or sum(item.file_size for item in archive.filelist) > 48 * 1024**2:
                raise Invalid("Excel file expands beyond the processing limit.")
        book = openpyxl.load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            sheet = book.worksheets[0]
            if (sheet.max_column or 0) > 250 or (sheet.max_row or 0) > MAX_ROWS + 1:
                raise Invalid("Excel sheet exceeds the row or column limit.")
            yield from sheet.values
        finally:
            book.close()
    elif ext == "xls":
        book = xlrd.open_workbook(file_contents=content, on_demand=True)
        try:
            sheet = book.sheet_by_index(0)
            for i in range(sheet.nrows):
                yield [xlrd.xldate_as_datetime(c.value, book.datemode) if c.ctype == xlrd.XL_CELL_DATE else c.value
                       for c in sheet.row(i)]
        finally:
            book.release_resources()
    else:
        raise Invalid("Choose a CSV, XLS or XLSX file.")


def csv_data(rows):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    headers, count = [], 0
    for row in rows:
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if not headers:
            headers = [str(value or "").strip() for value in row]
            if len(headers) > 250 or not all(headers) or len({h.casefold() for h in headers}) != len(headers):
                raise Invalid("Use up to 250 unique, nonempty column names.")
            writer.writerow(headers)
            continue
        if len(row) > len(headers) or count >= MAX_ROWS:
            raise Invalid("A row is wider than the header or the data exceeds 100,000 rows.")
        cells = [v.isoformat() if isinstance(v, datetime.date) else v for v in row]
        if any("\x00" in str(v) for v in cells):
            raise Invalid("Unsupported cell contents.")
        writer.writerow(cells + [None] * (len(headers) - len(row)))
        count += 1
        if out.tell() > LIMIT:
            raise Invalid("CSV data exceeds 12 MiB.")
    if not count:
        raise Invalid("No data rows. The existing table was left unchanged.")
    content = out.getvalue().encode()
    if len(content) > LIMIT:
        raise Invalid("CSV data exceeds 12 MiB.")
    return headers, count, content


def upload(name, content, table_id=None):
    boundary = os.urandom(24).hex()
    headers = {"X-API-Key": os.environ["MB_API_KEY"], "Content-Type": "multipart/form-data; boundary=" + boundary}
    parts = []
    if table_id is None:
        parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="collection_id"\r\n\r\n'.encode(),
                  os.environ.get("MB_COLLECTION", "root").encode(), b"\r\n"]
    filename = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_") or "spreadsheet"
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}.csv"\r\n'.encode(),
              b"Content-Type: text/csv\r\n\r\n", content, f"\r\n--{boundary}--\r\n".encode()]
    path = f"table/{table_id}/replace-csv" if table_id else "upload/csv"
    response, meta = fetch(os.environ["MB_URL"].rstrip("/") + "/api/" + path, headers, b"".join(parts))
    if not table_id:
        return int(meta["metabase-table-id"]), int(json.loads(response))
