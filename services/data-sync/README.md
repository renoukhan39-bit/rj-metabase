# Data sync

Enable Metabase uploads and choose the destination database in Admin settings. Create a dedicated Metabase API key with upload rights to the intended collection and replacement rights for its uploaded tables. The web application checks the signed-in Metabase administrator on every action. Use one instance and a separate volume for each workspace.

Set SYNC_ENV to the absolute path of a private env file containing MB_API_KEY and MB_COLLECTION (a collection ID or root). For Sheets, enable the Sheets API and set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN for an offline OAuth grant with the spreadsheets.readonly scope. Grant that Google account access only to approved spreadsheets. Any workspace administrator using this service can import those sheets. Viewers of the target collection may be able to read the imports.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.data-sync.yml up -d --build
```

Sign in on http://127.0.0.1:8080 and open http://127.0.0.1:8093/data-sync. For production, set SYNC_ORIGIN to your browser-visible HTTPS origin without a trailing slash and proxy /data-sync and its subpaths on the same host to port 8093, forwarding the session cookie. Use a trusted proxy with timeouts and a 12 MiB body limit. Keep the worker off the public network.

Drop a UTF-8 comma-delimited file or XLS/XLSX workbook. The first sheet and cached formula values are used. Choose New table or explicitly select a previous file import for replacement. For Sheets enter a URL or ID, a range including the header (for example Sales!A1:F2000), and a destination name. Choose manual, hourly or daily refresh. Automatic refreshes replace the entire selected range. The scheduler checks every minute and retries failures after 15 minutes. Switch to manual to pause. Save the volume containing model IDs, table IDs, schedules, spreadsheet IDs and ranges.

The maximum is 100,000 data rows, 250 columns and 12 MiB of CSV output. Blank rows are skipped. Empty results and changed headers stop replacement. Review source types before importing. If the remote upload succeeds and the service stops before writing its local mapping, check the collection before retrying.

Install requirements.txt and run `python -B -m unittest discover -s services/data-sync`. CI exercises a file drop against a disposable Metabase API fixture using Chrome. No provider credentials are required for these tests.
