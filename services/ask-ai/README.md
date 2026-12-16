# Ask AI

Deploy with the billing overlay from #14. Configure one workspace and its own billing volume first. Use the same RJ_WORKSPACE_ID and private RJ_BILLING_KEY for Metabase, billing and Ask AI. Set RJ_AI_CARDS to a comma-separated list of 1–30 approved saved question IDs and supply OPENAI_API_KEY through your deployment environment. Use small, reviewed aggregate questions without required parameters. Anyone with edit rights could change a question's output. Use a read-only collection for viewers and do not approve sensitive data for external processing.

```sh
docker compose -f docker-compose.local.yml -f docker-compose.billing.yml -f docker-compose.ask-ai.yml up -d --build
```

Sign in on http://127.0.0.1:8080 and visit http://127.0.0.1:8092/ask-ai. For HTTPS, set RJ_AI_ORIGIN to the external origin without a trailing slash. Proxy /ask-ai and /ask-ai/* on the Metabase host to port 8092 with its session cookie. Configure RJ_AI_MODEL to change the OpenAI model.

Every prompt checks the viewer's session, rechecks the selected question and runs it as the viewer. The app sends up to 50 rows, column labels, six recent messages and the current question to the Responses API with storage disabled. No generated SQL or tool calls execute. Chat history lives in the tab. Changing the selected question, losing access or changing accounts clears the conversation.

## Credit feedback

Credits are shared with Metabot and reset monthly in UTC. Administrators can subscribe through /pricing. The balance refreshes after a request and when returning to the tab. Use **Refresh credits** to check a plan change, regain access after an outage or update the available questions. A refresh never sends the prompt again.

| Result from /ask-ai/message | Credit handling |
| --- | --- |
| 200 answer or 502 model failure with `charged: true` | Billing confirmed one debit. The response includes the remaining balance and current plan limit. A new submission uses another credit. |
| 402 limit reached | No new debit or inference. The page disables submission until capacity returns. |
| 400 invalid or empty input, 401 expired session, 403 denied access | The service stops before billing. |
| 503 uncertain debit with `charged: null`, or a lost reply | A credit may have been used. The page checks the balance without retrying. If billing cannot be reached, sending stays disabled until a refresh succeeds. |

## Testing

Run `node --test services/ask-ai/test.mjs` with Node 22 or later. Set RJ_BROWSER_TEST=1 with Playwright and Chrome installed for the browser tests. By default the HTTP and browser tests use simulated upstream responses. With the billing service source present, set RJ_BILLING_TEST=1 to exercise real quota decisions on loopback, including out-of-order payment events. Payment and model provider responses remain simulated. The integration job runs `node --test services/ask-ai/live.mjs` against disposable Metabase and billing containers, creates two users and checks a private question, follow-ups, revoked access and the final credit. It uses a simulated inference response and needs no provider credentials. The job tests the billing implementation on the same revision. Malformed query rows are rejected before a debit. A partial model response is treated as a charged failure and the browser displays the confirmed balance.
