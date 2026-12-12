# Scheduled briefings

Run a single worker per workspace. Use a saved question that aggregates the period you want and has no required parameters. Each briefing includes up to the first five rows, subject to channel length limits. Use a scoped Metabase API key with access only to approved results. Review each recipient's access before deployment. Recipients can read exported data without a Metabase login.

## Configure jobs and credentials

1. Copy [jobs.example.json](jobs.example.json) outside the checkout. Replace the example question and destinations with approved values. Remove unused channels. Each job needs a unique lowercase slug, a title, a positive saved question ID, an IANA time zone, ISO weekdays (Monday is 1) and a local time in `HH:MM`. List each destination once per job.
2. Set `BRIEFINGS_FILE` to the absolute path of the schedule, readable by container UID 10001. Set `BRIEFINGS_ENV` to the absolute path of a separate private Compose env file containing `MB_API_KEY` and credentials for the enabled channels. Keep both files outside source control.
3. The Compose overlay sets `MB_URL=http://rj-metabase:8080` on its private network. For a standalone worker set `MB_URL` to the Metabase base URL including any path prefix. Use HTTPS outside a trusted private network. Omit credentials, query strings and fragments. Set `BRIEFINGS_DB` to a persistent writable SQLite path when running outside the container.

* Email uses implicit TLS with `SMTP_HOST`, `SMTP_PORT` (465 by default), `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM`.
* Slack uses one incoming webhook per destination. Store the webhook URL in the variable named by `webhookEnv`, for example `SALES_WEBHOOK`.
* WhatsApp Cloud uses `WA_PHONE_ID`, `WA_TOKEN` and `WA_VERSION` (the supported Graph API version for your app, including the v prefix). Use opted-in recipients in international digits without a plus sign. Configure an approved template in the specified language with one positional text parameter in its body and no other required fields. The flattened briefing is limited to 800 characters.

## Validate and start

Run the first command to validate the configuration offline. It performs no queries, sends no messages and leaves the delivery ledger untouched. An invalid configuration exits with code 2 in all modes. This check cannot authenticate a key, verify a question's permissions or establish provider delivery. After it succeeds, the second command starts the worker and can send due briefings immediately.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.briefings.yml run --rm --build briefings --check
docker compose -f docker-compose.local.yml -f docker-compose.briefings.yml up -d --build
```

The worker checks every 30 seconds and catches up on the same local day. Each due job runs its question once per attempt. A query failure suppresses all deliveries for that job on that attempt. A provider failure retries only the destinations still pending, after 1, 2, 4 and 8 minutes, up to five attempts that day. Each retry reads fresh question results. Recreate the worker after changing the schedule or credentials.

SQLite records accepted sends by job, local date, channel and destination. Protect and retain the volume because it stores destination identifiers. A crash between provider acceptance and a ledger write can cause a duplicate. Keep job IDs and Slack variable names stable across restarts.

## Verify delivery

Run `python3 -B -m unittest discover -s services/briefings -v` from the repository root with Python 3.12, time zone data and the OpenSSL command available. The tests use synthetic data and local TLS receivers for the saved question, email, Slack and WhatsApp. A simulated Slack outage verifies selective retry after reopening the ledger.

For an authorized staging check, use a separate workspace and ledger, one due job with a harmless known result and only approved test recipients. With the normal worker stopped, run the following command. **It sends real messages.**

```sh
docker compose -f docker-compose.local.yml -f docker-compose.briefings.yml run --rm briefings --once
```

Inspect the worker output for the job ID and each channel's `accepted` event. Independently confirm the expected content in the test mailbox, Slack channel and opted-in WhatsApp account. Repeat the command on the same local date with the same ledger and confirm there are no duplicate deliveries. Exit code 1 indicates at least one failed attempt. Exit code 0 also covers jobs that were already sent, were not due or exhausted their retries. Check the logs and the recipients before declaring success.
