# correlation-router

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Conversation affinity routing for [Hermes Agent](https://github.com/NousResearch/hermes-agent).**
When an agent session writes to a Matrix room through a raw client-API call, replies that arrive
in that room are re-routed back into the initiating session — instead of opening a room-local
session the initiator never sees.

## Why

In a multi-channel deployment, session identity is derived from the receiving channel:
`agent:<profile>:<platform>:<chat_type>:...<chat_id>`. An agent sitting in, say, a Feishu
session that sends a message to a Matrix room through `curl` (or any script) does not own the
replies — the Matrix adapter keys them into `agent:...:matrix:group:<room_id>`, a session with
no shared history with the initiator. The conversation's correlation is broken: the answer
lands where the question wasn't asked.

This is the plugin-space fix for that gap (upstream discussion:
[#44846](https://github.com/NousResearch/hermes-agent/issues/44846),
[#157964](https://github.com/NousResearch/hermes-agent/issues/157964)). Zero core changes —
only the public hook and context surface.

## How it works

Three pieces on public hooks:

1. **Outbound recording — `post_tool_call`.** Watched tool calls (default: `terminal`) have
   their arguments scanned for Matrix room ids. Each id found is recorded with the *currently
   bound* session key (`gateway.session_context.bound_session_key()`) into the plugin's
   profile-scoped durable sidecar (`ctx.state` → `~/.hermes/plugin-data/…/state.json`).
   Re-recording a room refreshes its TTL window.
2. **Inbound interception — `pre_gateway_dispatch`.** For every inbound event whose Matrix
   `chat_id` matches a live mapping, the plugin re-injects the text into the initiating
   session via `ctx.inject_message(content, session_key=…)` with a
   `[matrix - <room> - from <sender>]` prefix and returns `{"action": "skip"}` so the
   channel-default session never opens. This includes messages authored by *humans* in that
   room — a direct reply is delivered to the session that started the conversation.
3. **Delivery.** The injected turn runs in the initiating session; its reply goes out through
   that session's own adapter. The correlation loop closes where it started.

### Failure policy: fail open, always

| Refusal | Behavior |
|---|---|
| Target session belongs to another profile | `inject_message` returns `False` → normal routing |
| `allow_gateway_injection` not set | real gate refuses → normal routing |
| Target session no longer exists / dispatch fails | host refuses → normal routing |
| Sidecar corrupt / quota exceeded | mapping reads as a miss → normal routing |
| Any hook exception | logged, never raised into the host |

A broken correlation degrades to stock behavior; it never breaks the gateway.

### Echo safety

A reply loop must be impossible. Events are never intercepted when any of these hold:

- `event.internal` is set (host-injected turns),
- the event carries this plugin's injection metadata (`hermes_plugin_injection`),
- the sender is one of the gateway's own Matrix user ids (case-insensitive), gathered from
  live Matrix adapters and the configured `own_matrix_user_ids`.

(The platform adapters already drop self-authored messages before dispatch; the plugin-level
check is defense in depth.)

### Known boundaries

- **Same profile only.** `inject_message` cannot cross a profile boundary; a mapping whose
  initiating session lives in another profile fails open. Multi-profile deployments need the
  initiator and the Matrix adapter in the same profile.
- **Room ids only.** `#alias:server` forms are resolved server-side and never appear as a
  delivery `chat_id`, so they are not mapped.
- **Cold start.** Outbound sends that bypass watched tools entirely (a subprocess the agent
  spawns internally) leave no mapping; correlation then cannot be established.
- The initiating session must already exist for the keyed injection path (it does — it sent
  the outbound message).

## Install

Requires Hermes Agent ≥ 0.23.1 (verified on 0.23.1 and 0.23.4; plugin surface: `post_tool_call`,
`pre_gateway_dispatch`, `ctx.inject_message` with keyed targets, `ctx.state`).

```bash
hermes plugins install xuanyuezone/correlation-router
```

Notes from real-installer verification (0.23.1):

- Use the `owner/repo` shorthand. Passing a full `git+https://…` URL is mis-parsed by the
  0.23.1 installer (it builds a malformed `https://github.com/git+https:/github.com.git`
  URL and silently times out after ~300 s).
- This plugin is pure stdlib with zero dependencies — no special install flags are needed.
  Do **not** pass `--no-deps`: it silently leaves the plugin disabled.

Then enable it and open the injection gate in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - correlation-router
  entries:
    correlation-router:
      allow_gateway_injection: true
```

Restart the gateway. Verify: `hermes plugins list` shows `correlation-router`, and the log
shows `correlation-router active: ttl=72.0h watch_tools=['terminal']` at load.

## Configuration

All keys live under `plugins.entries.correlation-router.settings` (optional; defaults apply
when absent):

| Key | Type | Default | Meaning |
|---|---|---|---|
| `ttl_hours` | number | `72` | Lifetime of a room→session mapping. Expired entries are purged lazily on access. |
| `watch_tools` | string[] | `["terminal"]` | Tool names whose calls are scanned for outbound room ids. Add an MCP/tool name if the agent sends through a structured send tool. |
| `prefix` | string | `"[matrix - {room} - from {sender}]"` | Prefix template for re-injected replies; `{room}` and `{sender}` are substituted. |
| `own_matrix_user_ids` | string[] | `[]` | Extra Matrix user ids treated as this gateway's own for echo defense (the live adapters' ids are always included). |

Sidecar state: `~/.hermes/plugin-data/<namespace>/state.json` — one JSON key
(`mappings`), atomic writes, 10 MiB host quota, 512-entry cap with oldest-first eviction.
No memory-graph or session-store involvement.

## Behavior spec

| Scenario | Result |
|---|---|
| Reply arrives in a room the agent wrote to | skipped from the room's session, re-injected into the initiating session with prefix |
| Human replies directly in that room | same — delivered to the initiating session |
| Room not mapped (never written to) | stock routing, zero interference |
| Mapping older than TTL | purged, stock routing |
| Injection refused (gate/profile/dispatch) | stock routing (fail-open) |
| Bot's own message echoed in a room | not intercepted |
| Plugin-injected turn | never re-enters interception |
| `#alias:server` outbound target | not mapped (aliases never deliver) |
| Watched tool call without a bound session | no mapping recorded (nothing to return to) |

## Development

```bash
# unit tests (stdlib only; the plugin imports no host modules at test time)
python3 -m unittest discover -s tests

# container acceptance probe (official image, real host chain, one phase per process)
docker run --rm --entrypoint /opt/hermes/.venv/bin/python3 \
  -v "$PWD":/repo:ro nousresearch/hermes-agent:v0.23.4 \
  /repo/tests/probe_correlation_router.py --phase routing
# phases: off | routing | echo | ttl | gate-closed | cross-profile
```

Test fixtures use RFC 2606 reserved domains and fake tokens; nothing here talks to a real
homeserver or messaging endpoint.

## License

MIT — see [LICENSE](LICENSE).
