# n8n

Two workflows to import (**Workflows > Import from File**). Both contain placeholders only and are imported inactive. For the other direction, point an HTTP Request node at an [incoming webhook](integrations.md#incoming-webhooks); there is no template for it.

| File | Does |
|---|---|
| [sidus-webhooks.json](n8n/sidus-webhooks.json) | Receives [outgoing webhooks](integrations.md#outgoing-webhooks), checks the signature and timestamp, and drops repeats |
| [sidus-read-api.json](n8n/sidus-read-api.json) | Every 15 minutes, reads `/api/v1/attention` with a [read token](integrations.md#tokens) |

## Receive webhooks

1. Let the Code node load `crypto`: set `NODE_FUNCTION_ALLOW_BUILTIN=crypto` for n8n (for its task runner, if that runs separately) and restart it.
2. Import `sidus-webhooks.json`. In the **Verify** node, replace `REPLACE_WITH_SIGNING_SECRET`. The secret is then part of the workflow: remove it before you export or share it.
3. Activate the workflow and copy the webhook node's production URL.
4. In Sidus, under **Settings > Integrations > Outgoing webhooks**, enter that URL, choose events and turn it on. Copy the signing secret into the node (step 2). Deliveries refused before then are retried.
5. Add your own steps after **New event**. The event is in `$json`.

An accepted delivery gets 200, also a repeat, which goes no further. A bad signature or a timestamp more than 5 minutes off gets 401, so keep both clocks synchronised. Seen delivery ids are only kept for the active workflow, not for test runs; the last 1000 are kept.

Sidus refuses a URL on its own machine ([other limits](integrations.md#delivery)).

## Read the API

1. In Sidus, create a token under **Settings > Integrations**.
2. In n8n, create a **Header Auth** credential: name `Authorization`, value `Bearer sidus_int_...`.
3. Import `sidus-read-api.json`. In **Get attention**, replace `sidus.example` with your Sidus address and select the credential.

Each waiting item comes out as one item. For other data, change the path to `/api/v1/tasks`, `/sessions` or `/machines` and the field in **Split out** to match.

[Back to the README](../README.md)
