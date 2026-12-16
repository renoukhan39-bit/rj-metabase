# Data sync

## Deployment

Deploy this branch's Metabase image and the worker together. In Admin settings, enable uploads to a PostgreSQL database and select a writable schema. Use a dedicated schema for these imports. The warehouse connection must be able to create tables, insert and delete rows, use their sequences and lock the tables. The application database that stores Metabase settings can be separate.

Create a dedicated Metabase API key with upload rights to the intended collection and permission to update the uploaded tables. The worker verifies the signed-in Metabase administrator on every action. Use one worker and a separate persistent volume for each workspace. Never reuse mappings across Metabase instances.

Set SYNC_ENV to the absolute path of a private env file outside the checkout containing MB_API_KEY and MB_COLLECTION (a collection ID or root). For Sheets, enable the Sheets API and set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN for an offline OAuth grant with the https://www.googleapis.com/auth/spreadsheets.readonly scope. Grant that Google account access only to approved spreadsheets. Any workspace administrator using this service can import those sheets. Viewers of the target collection may be able to read the imports.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.data-sync.yml up -d --build
```

Sign in on http://127.0.0.1:8080 and open http://127.0.0.1:8093/data-sync. For production, set SYNC_ORIGIN to your browser-visible HTTPS origin without a trailing slash and proxy /data-sync and its subpaths on the same host to port 8093, forwarding the session cookie. Use a trusted proxy with timeouts and a 12 MiB body limit. Keep the worker off the public network.

## Import and refresh

Drop a UTF-8 comma-delimited file or XLS/XLSX workbook. The first sheet and cached formula values are used. Choose New table or explicitly select a previous file import for replacement. For Sheets enter a URL or ID, a range including the header (for example Sales!A1:F2000), and a destination name. Numbers and booleans use the underlying values. Use unambiguous date formats such as YYYY-MM-DD in Sheets because dates use the spreadsheet's formatting.

Choose manual, hourly or daily refresh. Automatic refreshes replace the entire selected range. Partial HTTP responses and malformed Sheets cells stop a refresh before any upload. The scheduler checks every minute and retries failures after 15 minutes. Switch to manual to pause. Back up the volume containing model IDs, table IDs, schedules, spreadsheet IDs and ranges.

For Excel and Google Sheets, numeric cells use the site's decimal separator at import and refresh. A failed settings lookup stops the upload. CSV and text cells keep their original contents, so use the site's number format in CSV files. If a previous import treated decimals as thousands, compare it with the source and reimport into a new table if the existing column type cannot store fractions.

The maximum is 100,000 data rows, 250 columns and 12 MiB of CSV output. Blank rows are skipped. Empty results, changed headers and changes that require altering column types stop replacement. Review source types before importing. Create a new import for an intentional schema change.

## Failure and recovery

New tables use POST /api/upload/csv. Refreshes use POST /api/table/:id/replace-csv-atomic and require HTTP 204. The endpoint reuses Metabase's upload permissions and limits. Older servers and unsupported drivers cannot refresh these imports. There is no fallback to the standard replace-csv endpoint. Pause schedules before downgrading either service.

PostgreSQL serializes writers, deletes the current rows and copies all batches in one transaction. Readers retain a complete snapshot while the new rows load. A lock timeout or failed write rolls back the data change. The table, grants, indexes and Metabase model remain in place. Generated row IDs can change and have gaps. Use source business keys for joins. Reserve capacity for the old and new rows, transaction logs and vacuum work.

A lost response, metadata sync failure or worker crash can occur after PostgreSQL commits and before the local success record is saved. Check the collection and query the model before retrying an uncertain first import. For an existing import, restore access or correct its source and repeat the full refresh on the same ID. A retry replaces the snapshot without appending duplicates.

## Verification

Use Python 3.12. From the repository root run the following commands.

```sh
python -m pip install -r services/data-sync/requirements.txt playwright==1.55.0 xlwt==1.3.0
python -B -m unittest discover -s services/data-sync -v
python -B services/data-sync/browser.py
```

Set `CHROME_BIN` to the path of a local Chromium executable to use it instead of the default Chrome channel.

The browser test requires Google Chrome. The Data sync workflow also builds both production images and uses a fresh Metabase instance with a disposable PostgreSQL 16 warehouse. It exercises permissions, actual Chrome drops for CSV, XLS and XLSX, model and dashboard queries, concurrent reads during a failed write, restart, recovery and scheduled refresh. Only the OAuth and Sheets responses in the warehouse test are simulated. The XLS writer is a test-only dependency.

Before rollout, use an approved test spreadsheet to verify a read-only offline grant, an edited value after refresh and the failure shown after access is revoked. Check that the model still returns the previous rows. Restore access and verify the next refresh succeeds.
