# Sourcing assistant

## Try it without company data

With the local dependencies installed, run `pnpm demo` from the project root.
It builds the React client and starts a loopback-only demonstration at
[127.0.0.1:8187](http://127.0.0.1:8187/). With a prebuilt client you can also
run `backend/.venv/bin/python backend/demo.py` directly. Stop with Ctrl+C.
Restart for a new sample schedule and a clean database. The temporary database
is not a place for real work. The demo bypasses the normal seed import, disables
dotenv, workbook sync and cloud classification, and uses no employee accounts.

1. Select **Ocean Demo** and click **stainless hex bolts**. The requested quantity is 250 EA.
2. Open **Sourcing assistant**. Ask "Who is cheapest?" or "谁最便宜？". At 24 EA per case,
   11 cases supply 264 EA with 14 extra. The lowest observed total is USD 220.
3. Choose **Check delivery**. That cheaper vendor is late. Harbor Tools costs
   USD 264 and arrives early. Bay Fasteners costs USD 330 and lands on the deadline.
   Another candidate has no verified arrival. Expand the evidence to see the reasoning.
4. Open **Tracking → USO-DEMO → Sourcing assistant → Plan & draft**.
   Harbor Tools was already tried for that line. Skipping it here does not
   penalize the vendor on every future job. **Find backups** searches beyond
   the saved candidates. It does not change the tracking list.
5. **Draft RFQ** creates a copyable inquiry. The buyer reviews it and sends it separately.
6. In a fresh product search try **dust pan**. **Past cases** cites a cleaning scoop.
   It does not use that purchase as a dustpan quote.
7. **Email evidence → Preview a vendor reply → Try example → Check reply** shows
   three item claims and no PO-only observation. The preview is never imported.

The disposable demo is independent of the persistent sample database.

## Architecture and limits

```text
React search or USO context
  -> FastAPI question contract, session, origin and payload checks
  -> explicit shortcut | offline classifier | opted-in provider
  -> one allowed intent or clarification
  -> local SQLite read snapshot -> shared ranking and delivery rules
  -> typed answer, evidence cards and optional RFQ text
```

The [client](../app/sourcing-assistant.tsx) displays up to five turns in
component memory. Closing the panel or switching context clears it. Each new
question uses the active item and filters, not earlier replies. The text selects
a task. To change the product, quantity, destination or deadline, edit the
search fields. Asking for a different date in the chat does not change the
benchmark. A tracked line has a **saved deadline**, not a live vessel link.
For a moving vessel date, reselect the vessel in product search.

The [local classifier](../backend/app/local_intent.py) compares a question to
hand-written, non-business English and Chinese examples. It applies TF-IDF
weighting, L2 normalization and nearest-neighbor cosine similarity. It asks
for clarification below 0.48 similarity or a 0.10 margin between the two
leading intents. Action and ambiguity checks also abstain. The numbers are
tuning choices, not probabilities. No user questions or mail train the classifier.
On the original 20 synthetic holdout questions the local router selected
9 of 12 supported tasks, abstained on the other 3, and rejected all 8 negative
examples. These aren't production accuracy estimates. Keep fresh evaluation data
separate from examples used to tune thresholds.

The [assistant service](../backend/app/assistant.py) supports eight local read-only
tasks and a clarification response. Search uses the original filters and the
current database, so fresh feedback may change answers. Compare always uses
the top three by recommendation score. Price ranks comparable order totals
in USD, excluding freight and taxes. Delivery shows known estimates and
counts unknowns separately. Find backups skips the suggested first contact (not necessarily the highest
score). In tracking it also skips tried vendors. Resuming a search from a
tracking line uses `excludeTriedFor` and reads the tried IDs on the server. Product search respects its
registered-only setting. Expanded tracking can include external vendors.
The UI displays reasons, price dates, packaging and arrival explanations.
See [scoring and evidence](ENGINEERING.md#matching-and-ranking).

A classifier cannot run SQL, mutate tracking, send messages, make purchases
or supply prices. The application computes the numbers and renders templates.
This is task-specific question answering, not unrestricted generative chat
or a vector database. The four core test files are
[local intent](../backend/tests/test_local_intent.py),
[provider transport](../backend/tests/test_ai_provider.py),
[assistant behavior](../backend/tests/test_assistant.py) and
[demo isolation](../backend/tests/test_demo.py).

## REST contract

- `GET /api/v1/assistant/status` returns the provider visible to the current
  session. This checks configuration, not credentials, quota or model availability.
- `POST /api/v1/assistant/ask` takes a question of 1–500 characters and exactly
  one of `search` or `trackingId`. Never send vendor records or scores in the request.
  A shortcut and `useAi: true` together are invalid. Responses label the mode as
  `local`, `shortcut`, `ai` or `fallback` for the original classifier. The optional
  case selector adds `case_model` or `case_fallback`. No matched cases means no
  model call. The new `history` and `plan` shortcuts run locally.

```json
{
  "question": "Who is cheapest?",
  "search": {"query": "stainless steel hex bolts", "quantity": 250, "unit": "EA"},
  "useAi": false
}
```

## Optional model classification

No account, deployment or subscription has been provisioned. The default is
`PROCUREMENT_AI_PROVIDER=off`. The demo and standalone mode without employee
authentication cannot use a cloud model. For the authenticated edition, obtain
company approval for external processing and check the provider's pricing,
data handling and supported deployment before enabling it.

Set these values in the **server** environment, e.g. the git-ignored
`backend/.env.local`. Never paste a key into a question, a Vite variable, a
screenshot, a commit or a shared chat.

```dotenv
PROCUREMENT_AI_PROVIDER=azure
PROCUREMENT_AZURE_RESOURCE=<resource-name-only>
PROCUREMENT_AI_MODEL=<deployment-name>
PROCUREMENT_AI_API_KEY=<secret-set-locally>
```

For OpenAI use `PROCUREMENT_AI_PROVIDER=openai`, an appropriate model ID in
`PROCUREMENT_AI_MODEL`, and an OpenAI API key. Omit the Azure resource name.
Restart the API or recreate the container using the original deployment
profile. A browser refresh alone does not load new environment variables.
Use only a model that supports strict JSON schema output and the configured
Chat Completions parameters. The [adapter](../backend/app/ai_provider.py)
targets api.openai.com or the public Azure OpenAI resource domain
`<resource>.openai.azure.com/openai/v1`. It does not implement sovereign-cloud
endpoints. An Outlook login or Power Automate connection is not a model key.
See [Microsoft structured outputs](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs)
and [OpenAI structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

Only signed-in editors or admins can select cloud classification for one typed
question. Editing or sending clears consent. The only user data sent to the
provider is that question, so do not type confidential information. Fixed
instructions and a schema accompany it. Search data, USO identifiers, email,
profiles, quotations and chat history are never automatically appended.
Local shortcuts always bypass the model. Responses are limited to a validated
intent; refusal, HTTP failures, timeout, invalid output or call budget exhaustion
fall back to local routing. The process-wide rolling guard allows ten attempted
requests per minute, resets on restart and is not a billing cap. No live
provider requests are part of the tests.

## Evidence and the local case selector

The search and tracking detail responses include a `brief`. **Plan & draft**
reads the context again, checks the currently eligible contacts, shows the
tradeoff and evidence, and prepares a draft only when a contact exists.
**Past cases** shows up to three linked results from the latest 300 sourcing
cases with outcomes. Alias groups, exact IMPA and TF-IDF cosine similarity
are retrieval signals. There is no embedding service. Unknown terms remain
unknown. See [matching](../backend/app/product_identity.py),
[case retrieval](../backend/app/retrieval.py), [alerts](../backend/app/risk.py)
and [cross-view tests](../backend/tests/test_decisions.py).

The optional [local case selector](../backend/app/case_selector.py) is **off
by default**. Set `PROCUREMENT_LOCAL_CASE_MODEL` in the backend process only
to a trusted model already installed on the same host. Do not use a cloud
alias or an untrusted daemon. Never send confidential information in a
question or product field. In a demo, pass the variable explicitly to the
process, as dotenv loading is disabled. Only demo sessions or an authenticated
editor/admin see the option. No service starts or downloads models.
Container loopback is not the Mac host.

Type a question, then choose **Ask local model about past cases**. This sends
`useLocalCases:true`, incompatible with cloud routing or a shortcut.
The selector receives the question and at most three product descriptions,
case dates and historical result labels. No raw mail, vendor fields, notes,
prices, case IDs or USO fields are appended. The endpoint is fixed to
`127.0.0.1:11434/api/chat` with redirects and environment proxies disabled.
One selection at a time; busy, invalid, unavailable or abstaining models fall
back to the ordinary case list. A selection can only move a cited case to
the top. The application renders the facts. It cannot change scores, prices,
dates, item contact status or email reviews.

The separate email preview and pending review workflow are described in
[Email sync](EMAIL_SYNC.md). See the [design review](REDESIGN.md) for limits
and priorities.
