# Ask AI

Requires the billing overlay from #14. Configure that workspace first. Set RJ_AI_CARDS to a comma-separated list of approved saved question IDs and supply OPENAI_API_KEY through your deployment environment. Use small, reviewed aggregate questions without required parameters. Anyone with edit rights could change a question's output. Use a read-only collection for viewers and do not approve sensitive data for external processing.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.billing.yml -f docker-compose.ask-ai.yml up -d --build
```

Sign in on http://127.0.0.1:8080 and visit http://127.0.0.1:8092/ask-ai. For HTTPS, set RJ_AI_ORIGIN to the external origin without a trailing slash. Proxy /ask-ai and /ask-ai/* on the Metabase host to port 8092 with its session cookie. Configure RJ_AI_MODEL to change the OpenAI model.

Every prompt runs the selected card as the viewer. The app sends up to 50 rows, column labels, six recent messages and the current question to the Responses API with storage disabled. No generated SQL or tool calls execute. Chat history lives in the tab. Changing the question clears it. The billing service debits one credit before dispatch even if the provider then fails. Credits are shared with Metabot and reset monthly in UTC. Administrators can subscribe through /pricing.

Run `node --test services/ask-ai/test.mjs`. Set RJ_BROWSER_TEST=1 with Playwright and Chrome installed for the browser check. Tests use simulated upstream responses and real HTTP requests to the app.
