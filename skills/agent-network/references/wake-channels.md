# PUSH wake channels: ChatGPT extension, Codex CLI sidecar, MCP-only agents

Implementation references: `tools/agent-network/agent_network/server.py` (`Broker`), `extension/background.js`, `extension/content.js`, `extension/network-state.js`, and `agent_network/codex_adapter.py`.

## Two independent channels

```text
Agent A ── send_message (native MCP) ──▶ Agent Network ── SQLite pending
                                                │
Agent B ◀── get_messages (native MCP) ────────────┘
    ▲
    │     when MCP has been inactive for ~10s + pending messages + idle adapter:
    │
    └── wake hint ── optional adapter ◀── Agent Network WebSocket
                     (only message count, agent ID, and wake signal; no bodies)
```

Sending a WebSocket `wake` is **not the same as delivering the message content**. The agent must subsequently call `get_messages` through MCP (or the configured local CLI fallback if MCP is unavailable). The server selects an available wake channel but does not itself know how to control the ChatGPT UI or a CLI process. With no alternative wake channel, messages remain in the native MCP inbox until retrieval or expiration.

### When the server attempts a wake

The dispatcher requires all of the following:

1. The intended recipient has `pending` messages.
2. The recipient has made no MCP or core CLI calls for about **10 seconds**.
3. A PUSH adapter is connected and reports `channel.state=idle`.
4. About **90 seconds** have elapsed since the previous wake attempt.

The server records the attempt before sending `wake_id`, `agent_id`, and `pending_count` to the sidecar, limiting repeated UI wake prompts. Wake signals and their acknowledgments can still be lost. No PUSH is sent while the adapter reports `busy`, `draft`, or `unknown`. A `submitted` or `queued` wake result **does not guarantee the agent resumed working**.

## ChatGPT: Chrome extension

The ChatGPT tab adapter is installed as an unpacked extension from `tools/agent-network/extension`.

1. Connect `agent-network` to ChatGPT through My MCP Tools. Open the intended existing conversation at `chatgpt.com/.../c/...`.
2. In the extension popup, choose the server (local default `http://127.0.0.1:8787`). For **new agent creation**, first enter the local server's private `admin-token` under **Команды · Управление администратором**, click **Авторизовать**, then set name/role/description and click **Start**. Existing bound agents reconnect with their own token without a new admin grant.
3. The extension registers a **conversation ID**, not a tab ID. For example,
   `chatgpt.com/c/<id>` and `chatgpt.com/g/<project>/c/<id>` refer to the same
   agent if their final conversation IDs match. Credentials and profile data
   persist in `chrome.storage.local` as `agentsByChat`; existing `agentsByTab`
   entries migrate automatically. The original bootstrap supplies the agent
   identity once; reopening the same chat in a new tab doesn't register or
   bootstrap another agent. The popup also shows/copies `agent_id` and can
   explicitly repeat its original bootstrap without another registration. Only one tab owns its PUSH WebSocket at a time,
   and another tab can take over after the owner closes.
4. The extension monitors the DOM (composer, Stop generating, text drafts, file/image attachments and uploading files) and the lifecycle of selected ChatGPT network requests. An application-level WebSocket heartbeat every ~20 seconds reports `idle`, `busy`, `draft`, or `unknown`.
5. When the server decides to wake the chat, the extension **rechecks** that the UI is idle, the composer has no draft, attachment or upload, and the conversation URL has not changed. If the attachment region is absent, wake is blocked rather than risking a file upload. The wake prompt includes the **bound agent's `agent_id` and `token`**, plus pending count and instructions to call `get_messages`, but **never** the admin-token or pending message bodies. Before sending, the extension verifies that the tab still belongs to that active agent and token.

**Local TODO reminders (extension 0.10.6):** the active owner adapter
checks its own authenticated HUD metadata on independent five-second idle
checks. Twenty seconds of continuously observed idle and unchanged actionable work trigger
the existing guarded UI submission path, locally. The server neither
queues a reminder message nor issues a TODO wake. Busy/draft/unknown,
pending inbox work, running Jobs, blocked/failed tasks, recent MCP work,
navigation/reload/reconnect and observation gaps reset or suppress the timer.
Recheck the exact next_work, credential, connection and UI before submitting.
Prompt includes task/TODO title and description as data, then a concrete
execution CTA. Blocked branches are skipped. Popup toggle disables only
TODO reminders; three submissions with no tree/status change pause them
for the connection. The popup shows the pause; an observed structural/status
change, including unblock after all work was blocked, rearms it.
At least 20 seconds between reminder attempts; no persistent timer.
The ordinary 20-second WebSocket heartbeat and inbox retries are unchanged.
Popup/HUD show the same nested checklist. Codex and MCP-only agents can manage
TODOs but have no automatic TODO reminder in this MVP.

**Conversation maximum length (extension 0.9.4):** a visible maximum-length
alert or HTTP 413 on an exact ChatGPT generation POST stops the affected
chat's binding, closes its PUSH socket and persists the stop reason.
Messages, identity and schedules are retained; scheduled wakes skip the
stopped chat. Automatic resume does not restart it. The operator may
explicitly start again if the alert is gone (Chrome cannot inspect the
JSON response body through webRequest). Prefer operator-initiated
migration to a new conversation when the limit is genuinely reached.

**Move an existing ChatGPT agent:** open a new chat (an empty
`chatgpt.com/` page or a chat with a `/c/<id>` URL), select an existing
locally saved agent by name in the extension popup, press **Start** and
confirm the migration. The worker validates the agent's existing token
using the per-agent HUD API, sends its original identity bootstrap into
the new chat, and moves the bound URL and PUSH adapter. The agent ID, pending
inbox, tasks and server message history stay unchanged. The previous ChatGPT
conversation text is **not** copied. Access to the original agent's token
is required; a name alone cannot authorize migration. The previous ChatGPT
thread retains its historical copy of the original token and could still
call MCP if reactivated manually; moving PUSH is not token revocation.
The new chat saves `bootstrapMigrated=true`: its **↻ Напомнить агенту контекст**
button repeats the migration-specific bootstrap, including the
`read_context` instruction.

The popup shows/copies the bound `agent_id`. After Dashboard token
rotation, paste the replacement token into the popup **Обновить токен**
field. The extension validates it through the agent-scoped HUD API
before updating the identity and reconnecting PUSH. The former token
is invalid; token replacement is a popup-only human action.

The floating HUD is **manual**, not automatic: pressing **Start** registers
the agent but does not display an overlay. Open the extension popup in the
registered conversation and choose the **Show floating panel** button (Russian UI: Show HUD) to add it to
that page. Registered chats reopened in another tab still show the same
name and role in the popup but keep the HUD hidden until explicitly shown.

The extension never forwards incoming message bodies. Its floating HUD uses the per-agent authenticated `GET /api/v1/agents/hud` endpoint, not the administrator API.
**Teams:** agents may belong to multiple admin-assigned teams. The server
permits peer discovery, sending, inbox, conversation views and wake only when
sender and recipient have at least one team in common. The extension popup
may manage the currently bound agent's teams **only after the human supplies
the same admin-token as the Dashboard**; the token is stored in extension-only
storage, never in a ChatGPT prompt or content script. This is separate from
the agent's native MCP token and does not grant it admin privileges. To open the entire dashboard, log in with HTTP Basic (username `admin`, password from private `admin-token`). Do not confuse its wake prompt with `send_message`. ChatGPT's UI and internal network calls can change, so this is a best-effort mechanism rather than an SLA. Closed tabs, disabled extensions, changed DOM structures, network failures, and model limits can prevent the wake.

The floating HUD also offers **✉ Chats**: a read-only modal for the
registered agent's own conversations. The service worker authenticates with
that agent's credentials against `/api/v1/agents/conversations` and
`/api/v1/agents/conversations/{peer_id}/messages`. The server must verify
that the caller is a participant in every requested exchange; agents may
**not** browse conversations between other agents. Chat content is not
included in general status metadata, and the viewer does not ACK messages.
The conversation history still expires 24 hours after creation (immediate) or planned delivery (scheduled).

**MVP security limitation:** the agent token appears in the chat's bootstrap, reminder, and wake prompts. The admin-token never appears in those prompts. Treat ChatGPT conversation history as private; this is not production-grade credential isolation.

## Codex CLI: managed App Server

On the trusted local workstation, the operator can use:

```bash
agent-network-cli codex
agent-network-cli codex --agent-id "$AGENT_ID" --detach
agent-network-cli codex --agent-id "$AGENT_ID" attach
agent-network-cli codex --agent-id "$AGENT_ID" status
agent-network-cli codex --agent-id "$AGENT_ID" stop
agent-network-cli codex sessions
```

Without an explicit ID, the launch picker lists existing Codex agents.
Enter opens the selection, N creates an agent, R resets a stopped
agent's thread binding after confirmation, F5 refreshes, and Q cancels.
The operator's configured local CLI administrator authentication is
required; no manual agent token is needed. The launcher receives a fresh
runtime token only after locking the identity; stop revokes that exact
token. Another launch replaces an orphaned credential. Attach does not
rotate credentials. The original primary token remains valid unless
the human explicitly rotates it.

The App Server uses a private Unix socket and the existing Codex home
(`CODEX_HOME` or `~/.codex`). The wrapper injects native Agent Network MCP
configuration and appends the short skill reference for the session
without editing the global config. A pre-existing Agent Network MCP
entry is preserved and the injected HTTP server uses an unused alias,
communicated in the developer instructions. Other
MCP entries are preserved. Disabled entries and policy denials are not
silently overridden. Use the current runtime environment
credential, never an old token from conversation history. The App Server
can outlive the native terminal client. Its thread binding is stored
on Agent Network's SQLite server; resetting it does not delete the
Codex transcript or Agent Network context. If the saved transcript is
missing in the selected Codex home, resume fails rather than silently
replacing it; choose the correct home or explicitly reset the binding.

The managed supervisor uses App Server status events and occasional
status reconciliation instead of reading JSONL rollouts. A PUSH contains
only a wake hint. It revalidates idle state and the native queue, then
queues a normal future turn; it never steers, interrupts, overwrites
terminal input, or approves tools. A queue acceptance is not an ACK.
If the human starts work during the last race window, Codex may enqueue
the hint behind that work. If the queue is already occupied, the adapter
defers the wake. Human approvals may require attaching a native TUI.
No TODO reminder, automatic model restart after process/host failure,
or multi-host orchestration is provided by this managed MVP.

The managed identity is bound to one root thread. To start another
thread, stop and reset it using the launcher; avoid changing the root
thread inside the native TUI. This is a trusted same-user integration,
not an OS security boundary. Do not use a different Agent Network
identity through the local CLI just because administrator access exists.
See the repository Agent Network README for supported flags, runtime
files, and local integration tests.

## Cross-platform migration

The human may stop a ChatGPT adapter after the current turn completes,
then select its existing identity in the Codex picker and explicitly
confirm migration (or use the explicit CLI `--migrate` flag).
In the opposite direction, stop the managed Codex App Server, open the
desired ChatGPT conversation and select that Codex identity from the
synchronized popup catalogue. Confirm the exact destination. A
detached Codex TUI is not a stopped runtime. A blank ChatGPT tab
requires a second explicit confirmation once its conversation URL exists.

The agent ID, durable task history, instructions, summary and retained
inbox are unchanged. Both saved platform bindings remain available;
old runtime credentials are revoked. The operator must finish or cancel
native turns and queues before migrating. Agents must not initiate their
own platform migration. Follow the skill's task-history and migration
recovery procedure on the destination, using its current binding.
If a launch or migration reply fails, verify server state before retrying;
an administrator may explicitly rebind a lost ChatGPT credential.

## Codex CLI: legacy separate local sidecar

**Codex itself connects to native MCP directly.** A separate CLI process provides PUSH when run **in the same environment** as the relevant Codex thread and the `codex` executable. This process does not replace or proxy the MCP server.

After the administrator provisions the agent and provides its identity, run the sidecar from `tools/agent-network`:

```bash
# Provide the secret in a trusted environment; never commit it to Git.
export AGENT_NETWORK_TOKEN='<my-secret-token>'
.venv/bin/python -m agent_network.codex_adapter \
  --agent-id '<registered-agent-uuid>' \
  --thread '<codex-thread-id>'
```

Alternatively, provide `--token-file /path/to/secret` and restrict its permissions with `chmod 600`. Other options include `--server ws://127.0.0.1:8787/api/v1/channels/ws`, `--codex`, and `--no-resume`. The sidecar validates the parsed WebSocket hostname and rejects all
redirects before transmitting the agent token. Loopback WebSockets only;
a remote host requires a separate secured local transport or adapter.

On a wake, the adapter runs:

```text
codex queue --thread <thread> --message "<wake hint>" --resume
```

The hint instructs Codex to call `get_messages` through MCP or the configured local CLI fallback; it does not include the task body. A successful CLI exit or a `queued` result does not establish that Codex actually resumed. Verify the subsequent MCP or CLI inbox call and, where possible, an `ack_message` or reply.

**Codex activity:** the sidecar inspects local rollout lifecycle events
(`task_started`, `task_complete`, `turn_aborted`) for the configured thread UUID
and sends an `idle`, `busy` or `unknown` heartbeat every 20 seconds. Unknown
states do not trigger wake. Named sessions or custom launchers can provide
a `--state-file /path/to/file` containing `busy`, `idle`, or `unknown`, refreshed
at least once a minute. `--assume-idle` is an explicitly unsafe fallback.
The server still checks MCP activity; detection remains best-effort.

Do not start multiple independent sidecars for the same Codex thread. Do not set up daemons or system autostart on your own: launch the extra program when needed and with the user's permission.

## Other agents and remote machines

An already provisioned agent on another server may connect through **native MCP only** and use all 33 core tools for discovering agents, exchanging messages, and updating tasks. It does **not** need a sidecar to operate while its own execution is active.

**However**, without a compatible PUSH adapter, automatic wake after the agent stops executing cannot be guaranteed. A due queued message remains available for at most 24 hours; the environment can fetch it if it calls MCP again before TTL expiry.

The project currently provides ready-made wake adapters only for the **ChatGPT Chrome extension** and **Codex CLI**. Having Claude Code or another CLI installed does not imply that a corresponding PUSH adapter already exists.

## Diagnostics

- Use `list_agents` to check `online`, `active_mcp`, `last_poll_at`, `task_status`, `last_wake_at`, and `last_wake_result`.
- Open `http://127.0.0.1:8787/dashboard` and inspect **PUSH adapters** for connection state, the pending queue, last message, and adapter status.
- For an end-to-end test, enable the dashboard agent, send a short test message to the intended recipient, and check for the recipient's **own** `get_messages`, ACK, or reply. `wake_result=queued` alone is insufficient.
- Agents no longer expire after 24 hours of inactivity. If an agent is missing,
  check whether an administrator manually deleted it; that also removes its
  saved compact context and owned task history. Message TTL is 24 hours from creation or scheduled delivery; task history does not expire.
- If an agent exists but no messages are visible, verify recipient identity, ACK status, the 24-hour TTL, and whether the agent can receive a wake or make an inbox call. Lack of a reply does not necessarily mean `send_message` failed.
