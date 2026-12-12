# Scheduled briefings

Run a single worker per workspace. Copy jobs.example.json outside the checkout and remove unused channels. Each job needs a unique ID, an IANA time zone, ISO weekdays (Monday is 1), local time in HH:MM and the ID of a reviewed saved question with no required parameters. Use questions that aggregate the period you want. The first five rows are included in plain text. Restrict the service key to a collection with approved results and review the recipients' rights before enabling a job. Recipients do not need Metabase access to read the message.

Point BRIEFINGS_FILE at that JSON file, readable by container UID 10001. Set BRIEFINGS_ENV to the absolute path of a private Compose env file containing MB_API_KEY and the variables for each enabled channel.

* Email uses implicit TLS with SMTP_HOST, SMTP_PORT (465 by default), SMTP_USER, SMTP_PASSWORD and SMTP_FROM.
* Slack uses one incoming webhook per destination. Store the webhook URL in the variable named by webhookEnv.
* WhatsApp Cloud uses WA_PHONE_ID, WA_TOKEN and WA_VERSION (the supported Graph API version for your app, including the v prefix). Use opted-in recipients in international digits without a plus sign. Configure an approved template in the specified language with one positional text parameter in its body and no other required fields. The flattened briefing is limited to 800 characters.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.briefings.yml run --rm --build briefings --check
docker compose -f docker-compose.local.yml -f docker-compose.briefings.yml up -d --build
```

The worker checks every 30 seconds and catches up the same day. It records accepted sends separately by job, day and destination in SQLite. Failure retries use exponential delays up to five total attempts that day. A crash between remote acceptance and the local write may cause duplicate delivery. The ledger stores destination identifiers. Protect the volume. Provider acceptance does not guarantee recipient delivery. Restart after changing the schedule. Use --once to process due jobs, which sends real messages. Run `python -B -m unittest discover -s services/briefings` to exercise the transports with no sends.
