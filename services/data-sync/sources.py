"""Convert tabular sources into the same bounded CSV format for Metabase uploads."""
import csv
import datetime
from decimal import Decimal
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


def fetch(url, headers, body=None, *, expected_status=None):
    with build_opener(NoRedirect).open(Request(url, headers=headers, data=body), timeout=90) as response:
        if expected_status is not None and response.status != expected_status:
            if response.status == 206:
                raise Invalid("Partial response. The source must return the complete snapshot.")
            raise Invalid("Unexpected Metabase response. Check the deployed version before retrying.")
        content = response.read(LIMIT + 1)
        if len(content) > LIMIT:
            raise Invalid("The response is too large. Narrow the selected range.")
        return content, response.headers


def token(env):
    form = urlencode({"client_id": env["GOOGLE_CLIENT_ID"], "client_secret": env["GOOGLE_CLIENT_SECRET"],
                      "refresh_token": env["GOOGLE_REFRESH_TOKEN"], "grant_type": "refresh_token"})
    body, _ = fetch("https://oauth2.googleapis.com/token", {"Content-Type": "application/x-www-form-urlencoded"},
                    form.encode())
    access = json.loads(body).get("access_token")
    if not isinstance(access, str) or not access.strip():
        raise Invalid("Google did not return an access token. Check the offline grant.")
    return access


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
           "/values/" + quote(source["range"], safe="") +
           "?majorDimension=ROWS&valueRenderOption=UNFORMATTED_VALUE&dateTimeRenderOption=FORMATTED_STRING")
    content, _ = fetch(url, {"Authorization": "Bearer " + token(env)}, expected_status=200)
    sheet = json.loads(content)
    if not isinstance(sheet, dict) or "error" in sheet or sheet.get("majorDimension", "ROWS") != "ROWS":
        raise Invalid("Google returned an invalid range.")
    rows = sheet.get("values")
    if not isinstance(rows, list) or not all(
        isinstance(row, list) and all(cell is None or isinstance(cell, (str, int, float)) for cell in row)
        for row in rows
    ):
        raise Invalid("Google returned an invalid range.")
    return rows


def xls_value(cell, datemode):
    if cell.ctype == xlrd.XL_CELL_DATE:
        return xlrd.xldate_as_datetime(cell.value, datemode)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_NUMBER and cell.value.is_integer():
        return int(cell.value)
    return cell.value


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
            if sheet.ncols > 250 or sheet.nrows > MAX_ROWS + 1:
                raise Invalid("Excel sheet exceeds the row or column limit.")
            for i in range(sheet.nrows):
                yield [xls_value(cell, book.datemode) for cell in sheet.row(i)]
        finally:
            book.release_resources()
    else:
        raise Invalid("Choose a CSV, XLS or XLSX file.")


def decimal_separator(env):
    # Session properties include effective defaults and environment overrides used by the upload parser.
    raw, _ = fetch(env["MB_URL"].rstrip("/") + "/api/session/properties", {}, expected_status=200)
    try:
        formatting = json.loads(raw)["custom-formatting"]
        separators = formatting.get("type/Number", {}).get("number_separators", ".,")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Invalid("Could not read the Metabase number formatting settings.") from error
    if separators not in (".", ".,", ",.", ", ", ".’"):
        raise Invalid("Check the Metabase number formatting settings.")
    return separators[0]


def csv_data(rows):
    separator = None

    def cell(value):
        nonlocal separator
        if isinstance(value, datetime.date):
            return value.isoformat()
        if isinstance(value, float):
            number = Decimal(str(value))
            if not number.is_finite():
                raise Invalid("A spreadsheet number is not finite.")
            if separator is None:
                separator = decimal_separator(os.environ)
            return format(number, "f").replace(".", separator)
        # The upload parser treats columns of bare 0/1 as Boolean. Keep true Booleans and text intact.
        if type(value) is int and value in (0, 1):
            return "0" + str(value)
        return value

    out = io.StringIO(newline="")
    writer = csv.writer(out)
    headers, count = [], 0
    for row in rows:
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if any("\x00" in str(value) for value in row):
            raise Invalid("Unsupported cell contents.")
        if not headers:
            headers = [str(value).strip() if value is not None else "" for value in row]
            if len(headers) > 250 or not all(headers) or len({h.casefold() for h in headers}) != len(headers):
                raise Invalid("Use up to 250 unique, nonempty column names.")
            writer.writerow(headers)
            continue
        if len(row) > len(headers) or count >= MAX_ROWS:
            raise Invalid("A row is wider than the header or the data exceeds 100,000 rows.")
        cells = [cell(value) for value in row]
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
    # A separate endpoint makes older servers fail closed. Never retry a failed refresh with replace-csv.
    creating = table_id is None
    path = "upload/csv" if creating else f"table/{table_id}/replace-csv-atomic"
    response, meta = fetch(os.environ["MB_URL"].rstrip("/") + "/api/" + path, headers, b"".join(parts),
                           expected_status=200 if creating else 204)
    if creating:
        table, model = int(meta["metabase-table-id"]), int(json.loads(response))
        if min(table, model) < 1:
            raise Invalid("Missing Metabase table or model ID. Check the collection before retrying.")
        return table, model
