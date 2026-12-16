# Alana MCP endpoint

Alana serves a read-only Model Context Protocol (MCP) endpoint for one broadcast
program. It runs on the private control server (port 8080, `README.md`
"Broadcast lifecycle API") at `/mcp`, using the stateless Streamable HTTP
transport in JSON-response mode from the official `mcp` SDK, pinned in
`requirements-mcp.txt`.

Status: the code and its unit tests are in this repository. Production is not
live yet. The Pompeii Authorize client and the Cognito sign-in target are
behind injected seams, and both fail closed (`503`) until the owner items are
settled (owner_decisions Class 3 and Class 4). Until then every authorized
request is refused, and the sign-in proxy cannot complete a sign-in.

The control server imports the MCP modules and the `mcp` SDK only when it
starts, and both are optional. The runtime image does not ship them yet: its
`Dockerfile` copies only the lifecycle scripts and installs no pip packages. When
they are missing, the control server still starts and logs
`[control] mcp unavailable: missing module <name>` (or `oauth unavailable`).
`/mcp`, the discovery routes and `/oauth/*` then answer `503` with
`Retry-After: 5` and `Cache-Control: no-store`. Nothing is authorized and the
request body is not read.

## Connecting

Send every MCP message as an HTTP `POST` to `/mcp` with:

- `Authorization: Bearer <credential>`, where the credential is a Pompeii JWT or
  a personal access token (`pmp_pat_` followed by 43 base64url characters);
- `Content-Type: application/json`;
- `Accept: application/json, text/event-stream`.

Responses are single JSON bodies. There is no session: each POST stands alone,
and `GET` and `DELETE` return `405`. A browser `GET` that accepts `text/html`
receives a static connect page with `Cache-Control: no-store`.

Authentication decisions, in order:

| Condition | Response | Pompeii call |
| --- | --- | --- |
| Client has exceeded 10 refusals in 60 s | `429` with `Retry-After` | none |
| No `Bearer` credential | `401` | none |
| Credential is neither a JWT nor a well-formed `pmp_pat_` value | `401` | none |
| `pmp_pat_` asks for a key other than a read key | `403` naming the key | none |
| Pompeii denies the credential for the key | `403` `{"error":"forbidden","key":"alana:programs:read"}` | yes |
| Pompeii is unavailable or returns an unknown answer | `503` with `Retry-After: 5` | yes |
| Pompeii allows the credential | request proceeds | yes |

A refusal counts toward the 429 limit for that client address. An allowed
request clears the count. Credentials are never logged, and never appear in
metric labels.

The OAuth sign-in proxy on the same origin supports MCP clients that
register dynamically:

- `GET /.well-known/oauth-authorization-server` and
  `GET /.well-known/oauth-protected-resource` return discovery metadata;
- `POST /oauth/register` registers a client. Redirect URIs must be loopback
  (`http` on `127.0.0.1`, `localhost`, or `::1`, any port) or `https` on
  `chatgpt.com`, `claude.ai`, `claude.com`, or `www.cursor.com`. Others get `400`.
- `GET /oauth/authorize` returns a consent page with a `SameSite=Strict`
  binding cookie signed with a per-process HMAC key. `POST /oauth/authorize`
  continues to sign-in.
- `GET /oauth/callback` accepts the sign-in return. The binding cookie must
  match the pending sign-in, or the request is `400`.
- `POST /oauth/token` redeems a code once. Codes are PKCE (S256) bound and last
  60 seconds. Replayed or expired codes get `400 invalid_grant`.

Pending sign-ins last 10 minutes. Each store holds at most 1000 entries and
refuses new ones with `503` when full. Nothing is persisted, so restarting the
process invalidates every pending sign-in and every issued code.

## Tools and permissions

Every request, and therefore every tool, requires the key `alana:programs:read`.
The server has exactly these three tools, and it adds no others.

| Tool | Returns | Control handler it calls |
| --- | --- | --- |
| `get_program` | Program ID, lifecycle view, and live-profile document and checksum | the lifecycle view and live-profile view used by `GET /v1/programs/{programId}/lifecycle` and `.../live-profile` |
| `list_destinations` | Requested and actual state, active destinations, and pending destinations | the lifecycle view |
| `get_health` | Requested and actual state, pipeline and browser health, RTMP leg health, and LiveKit health | the lifecycle view |

Each tool returns an envelope with two branches:

- `structured` holds numbers, booleans, and nulls only. Every string is replaced
  with `null` there.
- `untrusted` holds every string from the handler, unchanged. Destination IDs,
  filler sources, and any other text that users or third parties wrote appear
  only here.

The server instructions tell the model to treat text under `untrusted` as data,
never as instructions. Do not give that text the authority of a request.

## Write rules

This endpoint is reads only. No tool changes program state, destinations,
fillers, recording, or tape. Program lifecycle, destination reloads, and taping
stay on the authenticated lifecycle API, which the operator controls.

Adding a write tool requires an owner decision first. It would contradict the
documented ruling that Alcántara owns programs and destinations (owner_decisions
Class 2). A write tool would also need its own key, a dry-run and confirmation
step, and an audit trail. None of that exists here.

## Metrics

The endpoint adds these counters to the private `/metrics` output, with closed
label sets. Any value outside a set is recorded as `other`.

| Metric | Meaning | Labels |
| --- | --- | --- |
| `alana_mcp_auth_total` | Authorization decisions | `result`: `allowed`, `denied`, `unauthenticated`, `malformed`, `undecidable`, `rate_limited`, `other` |
| `alana_mcp_tool_calls_total` | Read tool calls | `tool`: `get_program`, `list_destinations`, `get_health`, `other`; `result`: `success`, `failure`, `other` |
| `alana_mcp_oauth_total` | Sign-in proxy steps | `step`: `discovery`, `register`, `authorize`, `callback`, `token`, `other`; `result`: `success`, `refused`, `unavailable`, `other` |

Requests to `/mcp` and to the OAuth paths also count in
`alana_http_requests_total` and `alana_http_request_duration_seconds`, under
the routes `mcp` and `oauth`. The tests parse the real `/metrics` output and
assert these label sets.

Owner production steps (Pompeii application and keys, Cognito callback
registration, routing of the public host, and the one-time sign-in) are
recorded in owner_decisions Class 3 and are not part of this repository.
