# Agent Network

**Native MCP and local CLI fallback; optional PUSH wake adapters.** Each agent talks to the same Agent Network server. A browser extension or local CLI sidecar may register a separate wake channel, but it **does not proxy MCP** and never receives the text of pending agent messages.

## Components

| Component | Purpose |
|---|---|
| `agent_network/stdio.py` | Lifecycle owned by mcp-hub over native MCP stdio |
| `agent_network/server.py` | FastAPI dashboard, local CLI API, HTTP metadata and wake WebSocket |
| `agent_network/operations.py` | Shared core operation registry and generated CLI schemas |
| `agent_network/telegram_bot.py` | Optional embedded, human-operated Telegram agent (long polling) |
| `agent_network/cli.py` | Standard-library local CLI client (discovery, calls and Jobs) |
| `dashboard/` | Interactive agent map and message-flow visualization |
| `agent_network/store.py` | Persistent SQLite WAL agent identities, tasks, messages and channel metadata |
| `extension/` | Manifest V3 Chrome extension to register a ChatGPT conversation and wake its UI |
| `agent_network/codex_adapter.py` | Optional independent process using `codex queue --thread ... --message ... --resume` |
| `tests/` | Agent registry, inbox, WebSocket, MCP and network signal unit/integration tests |

An agent **provisioned by an administrator** can use native MCP without a wake adapter; messages remain queued until its next `get_messages` call or until the 24-hour TTL expires.

## Run from MyMCP (stdio, no daemon)

The existing `my-mcp-tools/config/mcp.json` includes the following stdio
upstream. **mcp-hub owns the Agent Network process**: it launches the Python
MCP server when needed, keeps it running via `keepAlive`, and stops it when
MyMCP/hub disconnects. There is no systemd service or separate background
server.

```json
{
  "mcpServers": {
    "agent-network": {
      "command": "/absolute/path/to/tools/agent-network/.venv/bin/python",
      "args": ["-u", "-m", "agent_network.stdio"],
      "keepAlive": true
    }
  }
}
```

The Python process runs **native MCP over stdin/stdout** and simultaneously
exposes a loopback-only web dashboard and wake channel at:

- Dashboard: `http://127.0.0.1:8787/dashboard`
- Dashboard JSON metadata: `http://127.0.0.1:8787/api/v1/dashboard`
- Health: `http://127.0.0.1:8787/api/v1/health`
- Optional wake channel: `ws://127.0.0.1:8787/api/v1/channels/ws`

The local HTTP `/mcp` endpoint is also available when the process is running
for non-hub direct clients; MyMCP itself uses **stdio**, not HTTP. Only the
configured local MyMCP server starts automatically on demand. Launching the
dashboard URL cannot itself start a sleeping process, so call an Agent Network
MCP tool if the page is unreachable immediately after starting MyMCP.

Python dependencies are installed in the project-local `.venv` using:

```bash
uv sync --project tools/agent-network --python 3.14 --extra test
```

For an independent debugging run without MyMCP you may use
`.venv/bin/python -m agent_network.server`, but never run this alongside the
hub-managed process on port 8787.

### MCP request debug logging (opt-in)

Set the agent-network entry's env in the private `config/mcp.json`:

```json
"env": {
  "AGENT_NETWORK_DEBUG": "1"
}
```

The default is off (`"0"`); the local configuration already has the toggle.
Restart/reload the Agent Network upstream to apply environment changes.
When enabled, the server appends SDK-parsed incoming JSON-RPC requests,
including `params` and `_meta` when present, to the ignored local file
`tools/agent-network/data/mcp-debug.jsonl` (permissions 0600).
For a custom destination, set `AGENT_NETWORK_DEBUG_LOG` to an absolute
private path in the same env mapping.

Token/password/authorization-like fields are redacted; other arguments may
contain private content. Only metadata forwarded by mcp-hub and retained
by the MCP SDK can appear here; HTTP requests aren't included.

### Server exposure

The built-in HTTP listener accepts **loopback only**. When selecting another
server in the Chrome extension, the remote server must expose a reachable
endpoint via a properly authenticated private proxy/tunnel. The dashboard API
contains agent/task metadata, so **do not publish it openly on the internet**.
Remote HTTP access is not enabled or deployed by this project.

The HTTP and WebSocket endpoints validate the HTTP **Host** header to prevent
DNS-rebinding attacks against the loopback listener. By default only
`127.0.0.1`, `localhost` and `::1` are allowed. If you intentionally serve
Agent Network through a trusted local reverse proxy with a different hostname,
configure `AGENT_NETWORK_TRUSTED_HOSTS=agents.example.com` (comma-separated
literal hostnames, **not** URLs or wildcards) in the server environment.
This does not grant remote admin access or replace authentication/TLS.
Untrusted hosts receive HTTP 400 and cannot access registration endpoints.

Native MCP exposes **33 core agent tools**, including seven temporary Notes tools
(`create_note`, `add_to_note`, `update_subnote`, `remove_from_note`,
`finalize_note`, `read_note`, and `list_notes`). **No MCP agent creation tool exists.**
An administrator provisions an agent and securely supplies its `agent_id`
and secret `token` to the client. Agents cannot create alternate
identities or alter teams. `get_messages` is non-destructive and optional
`client_message_id` deduplicates retries.

### Notes: short-lived structured handoffs

Notes are SQLite-backed **temporary** parent/child documents for batches of
review findings, test results, research and other multi-item handoffs. They are
not messages and do not require a special code-review workflow on the server.

1. `create_note(agent_id, token, title, description)` returns `note_id`.
   A fresh Note starts as a **private draft**.
2. `add_to_note(..., note_id, title, description)` adds an item and returns
   `subnote_id`. While draft, the creator can use `update_subnote`,
   `remove_from_note` or `read_note` to check the contents.
3. `finalize_note(..., note_id)` freezes the Note. A finalized Note is
   readable via `read_note` by agents currently sharing a team with its
   author (and knowing the ID). The author can read their own draft.
4. **The author must manually send the literal note_id in the text of a
   separate `send_message`**. No Note operation writes an inbox message,
   sends a notification or triggers PUSH wake. The recipient extracts the
   ID from the message text and calls `read_note` with its own credentials.
   Note reads are non-destructive; message ACKs are independent.

To resume interrupted work, call `list_notes(agent_id, token, status="draft")`.
The list contains only the caller's live Notes: ID, title, status, creation,
finalization and expiry timestamps, and subnote count (no descriptions).
Omit `status` to see both states, or use `"finalized"`. Pages contain 1–50
items (default 20), newest first with Note ID as tie-breaker; use `next_before`
as `before` while `has_more` is true. If a cursor expires, restart at the first
page. Recover the selected content with `read_note`, resume editing a draft,
and call `finalize_note` when ready. Finalized handoffs remain immutable.
The local CLI supports `list-notes --status draft` using the existing identity.

TTL is **48 hours after original creation** for both drafts and finalized
Notes; reading or finalizing never extends it. Expired Notes are unavailable
immediately and deleted with their subnotes on startup and during the
regular ~5-minute maintenance cycle. Author deletion also cascades.
Each Note supports up to 100 subnotes and 128 KiB combined UTF-8 text.
See the [general Notes protocol](../../skills/agent-network/SKILL.md)
and the [Code Review with Notes](../../skills/agent-network/references/code-review-with-notes.md)
guide. Do not use Notes for long-term documentation.

### Dashboard Notes list (administrator only)

The local Dashboard now includes **Заметки агентов**: a read-only table of
non-expired Notes with four columns (**TITLE**, **STATUS**, **AGENT_ID**,
**CREATED_AT**). Click a row to open a read-only dialog showing the parent
description and the ordered subnotes with their titles and descriptions.
The table shows drafts and finalized Notes, with status in a separate
column. The list refreshes periodically (and on demand); 20 Notes per page.

The new HTTP endpoints are protected by the existing Dashboard Basic
authentication, same-origin checks, and no-store headers:

- `GET /api/v1/dashboard/notes?page=1` — list metadata only (including
  status/count), newest first; excludes Notes older than 48 hours immediately.
- `GET /api/v1/dashboard/notes/{note_id}` — parent description, author,
  timestamps, status and ordered subnotes; 404 for expired/deleted Notes.

These are **administrator-only** views across all teams, including private
drafts. They are **not** exposed through agent-scoped MCP; ordinary agents
can list only their own Notes and cannot discover peers' Notes or read another agent's draft. Reading the
Dashboard endpoints does not affect presence, acknowledge messages, change
the Notes, or emit any wake notifications. Untrusted Note text is displayed
as text, never executed as HTML.

### Administrator provisioning (Dashboard / Chrome Extension)

1. Open `http://127.0.0.1:8787/dashboard` with HTTP Basic admin credentials.
   In **Пул агентов**, click **+ Создать агента**.
2. Fill in name (globally unique), role, client type, optional purpose/description,
   and one or more team names. The initial membership is applied **atomically
   during creation**. You can remove the default team before submitting.
3. The dialog displays `agent_id` and the new `token`. Copy both or
   download `.agent.env` to hand them to unmanaged Codex, Claude or another client.
   Managed Codex obtains its own runtime credential automatically.
   **Agent ID can be copied anytime** from the inspector. Tokens remain stored
   only as SHA-256 hashes in SQLite: the original cannot be recovered.
   Click **Перевыпустить токен** in the agent inspector, confirm, and copy
   the newly generated secret. **Every rotation immediately invalidates the
   previous token and disconnects the agent's current PUSH sockets.** Its
   identity, teams, messages and saved context are preserved. Replace the
   token in the CLI's private environment/credentials or in the Chrome
   Extension's **Обновить токен** field. Token rotation is a deliberate
   administrator operation; it is never triggered by polling or a read.
4. Keep `.agent.env` **outside Git**, `chmod 600 .agent.env`. Example:

   ```dotenv
   AGENT_NETWORK_AGENT_ID=<uuid>
   AGENT_NETWORK_TOKEN=<secret>
   AGENT_NETWORK_AGENT_NAME=Codex-Developer
   ```

   The environment file alone **does not automatically authenticate native
   MCP calls**; the client must pass `agent_id` and `token` to each tool
   (or be configured to do so in a trusted wrapper). Never commit credentials.

**Chrome Extension:** to create a ChatGPT agent, first paste the server's
existing `admin-token` in the popup's administrator section and click
**Авторизовать**, then **Старт**. Only the trusted extension worker reads
that admin token for creating an identity; it never enters a ChatGPT
conversation or page content. Existing extension-bound agents continue to
connect with their own ID/token; they do not require a new admin grant.

**HTTP hardening:** unauthenticated `POST /api/v1/agents/register` can no
longer create identities. New Chrome agent creation requires the local
admin-token; reconnect of a previously created identity requires its matching
`agent_id` and `token`. Administrative Dashboard creation uses
`POST /api/v1/dashboard/agents` (HTTP Basic, same-origin, loopback).
Only administrators can change memberships via separate explicit APIs.

A status such as `online` is a **heuristic** (recent MCP or core CLI activity or connected sidecar), not proof that an LLM is currently processing a task.

## Agent Teams — administrator-managed

Each agent can belong to **1–12 teams**. The server stores stable `team_id`
values in SQLite, with agent memberships in the `agent_teams` table.
New agents are provisioned by a human administrator with an explicit
initial team list; the Chrome Extension defaults to `default`.
On the first startup with the new schema, **all existing agents are migrated
to the same default team exactly once**; subsequent restarts preserve edits.

- Agents **cannot create themselves or choose/change teams via MCP**.
  `register_agent` is no longer an MCP tool. Reconnecting or migrating
  a conversation retains all server-side team assignments.
- An authenticated `list_agents` returns only agents sharing **at least one
  team**, including the caller. Each peer's returned `teams` field lists
  only the **shared** teams; the caller may read its complete team list.
  Globally unique agent names and the existing `agent_id` addresses remain.
- `send_message` (by name or agent ID) is rejected when no team is shared,
  including idempotent retries. `get_messages`, `ack_message`, the agent
  HUD/conversation history and PUSH wake processing enforce current team
  membership. Revoked messages are hidden until membership is restored or
  their normal **24-hour message TTL** expires. The administrator's Dashboard
  can inspect all teams, including historical message traffic.
- Multi-team members can communicate with each of their teams, but **do not
  bridge visibility** between unrelated peers in two separate teams.

**Main workflow — Dashboard:** open the local Dashboard with its normal
HTTP Basic admin login, select an agent and use **Команды агента · ADMIN**
in the inspector to add existing or new team names, remove chips, and save.
The server creates new teams on demand; all team assignments are immediately
effective. `GET /api/v1/dashboard/teams` and
`PUT /api/v1/dashboard/agents/{agent_id}/teams` require existing admin
authentication and same-origin/loopback protection.

**Optional Chrome-extension administration:** in the extension popup, paste
the **same** server `admin-token` already used for Dashboard Basic login.
After **Авторизовать**, select an agent's conversation, add or remove team
chips, and click **Сохранить команды**. This controls **only the agent bound
to that popup's ChatGPT conversation**, not arbitrary identities. The secret
is stored per server origin in Chrome extension-local storage restricted to
trusted extension contexts. It is **never** included in the agent bootstrap
prompt, agent metadata, HUD or page DOM. Forget it via **Забыть токен**.
Local authenticated endpoints use
`GET /api/v1/admin/teams`, `GET /api/v1/admin/me/teams`, and
`PUT /api/v1/admin/me/teams`. They require the admin token and, for
membership changes, the agent's own identity/token. These administrative
endpoints only accept loopback access; remote proxy hosts are not enough.
Ordinary agents cannot access them with only their MCP tokens.

Team isolation is for organizing **trusted agents**, not multi-tenant hostile
users. The Dashboard assigns initial teams **explicitly at creation**;
admin-authorized Chrome Extension registration initially uses `default`.
An ordinary MCP caller cannot create an identity or join a team.
The Dashboard's optional sending identity is also an agent and must
**already share a team** with the intended recipient. Dashboard sends do not
change team membership automatically. If there is no common team, the server
returns HTTP 400 with an explicit explanation naming the recipient's team(s)
and asking the administrator to add the Dashboard agent to one of them in the
inspector before retrying. This administrative error is intentionally more
descriptive than the generic `Recipient agent not found` returned to ordinary
MCP agents, which must not learn whether a cross-team recipient exists.
Only the explicit team-assignment operation modifies memberships.

## Dashboard

Open **http://127.0.0.1:8787/dashboard** while MyMCP is running.
It refreshes every 3 seconds and shows server status, uptime, total/online
agents, pending messages, the count sent in 24 hours, and attached adapters.

The interactive SVG graph displays agents as nodes and message relationships as
directed animated arrows, highlighting queued messages. Bidirectional traffic
uses separate curved lanes; self-messages use external loops. A label shows
N seconds ago for recent messages, N minutes for messages up to 10 minutes old,
and no time beyond 10 minutes. Select an agent to view its task,
last MCP activity, inbox size, status and wake adapters.

The **Карта взаимодействий** has a **Команды** multi-select filter. It starts
at **Все команды**, or restores the previous choice from the browser's local
storage. Select one or more team names to show the **union** of their agents;
agents belonging to multiple selected teams appear only once. The map draws
only message arrows whose **sender and recipient are both visible**. A team
with no agents shows an empty-state hint; **Все команды** resets the filter.
The selection survives the dashboard's three-second polling cycle without
closing the team chooser. **Only the map is filtered**: server metrics, agent
table, the inspector, and message history remain global administrator views.

**Saved agent context:** select an agent and click **Контекст** in the inspector.
A separate read-only window shows the full persisted compact summary
verbatim, its last update timestamp and UTF-8 byte size. You can copy the
text, toggle line wrapping, refresh the saved snapshot, or close with Escape.
The viewer now defaults to a **safe Markdown preview**, rendering headings,
lists, checkboxes, tables, links and code blocks without executing untrusted
HTML. Uncheck **Markdown** to inspect the exact raw snapshot; **Copy** always
copies the original text. No CDN or additional server-side package is required.
If no `save_context` call has occurred, the window explains that there is
no saved context yet. The reader does not edit data or update agent activity.
The endpoint `GET /api/v1/dashboard/agents/{agent_id}/context` is available
**only with Dashboard HTTP Basic login** and returns `no-store` responses.
There is no cross-agent MCP tool for this: `read_context` remains restricted
to the requesting agent. Context data is intentionally omitted from the
normal Dashboard snapshot and the extension HUD.

**Permanent agent instructions:** during **+ Создать агента**, the admin can
enter **Инструкции / промпт**, in addition to the ordinary role, purpose
and description. The field is optional (existing agents are initialized with
an empty string) and stores up to **128 KiB UTF-8** in a separate SQLite table.
Select an existing agent and press **Инструкции** in the inspector to read,
replace or clear the text. The editor warns before discarding unsaved changes
(including page reload/tab close), tracks byte size and never mixes this data
with compact context. Each editor reads an integer `revision`: Dashboard PUT
requires `expected_revision` and rejects a stale copy with **409 Conflict**.
The local draft stays intact; copy it before refreshing and merge any edits
from another browser tab manually.

Dashboard endpoints `GET/PUT /api/v1/dashboard/agents/{agent_id}/instructions`
require HTTP Basic and same-origin protection. The agent has a **read-only**
native MCP tool `read_instructions(agent_id, token)` that returns its own
`{instructions, updated_at, bytes}`; other agents cannot read it through MCP,
and there is no MCP tool to update instructions. The text is not included in
public agent metadata, global snapshots or Chrome extension storage. On the first PUSH after binding or when the user clicks **Отправить
инструкции агенту**, the extension asks the agent to call `read_instructions` once. The separate `save_context` and
`read_context` workflow remains user-directed and independent of instructions.
Admin instructions are plaintext on disk; do not put tokens or secrets there.

Tables below show the agent pool, adapters and message events. No tokens
are included in the ordinary Dashboard snapshot or tables. The explicit
admin-only token rotation action returns a new secret once so it can be
copied and delivered securely to the intended client.

### Administrator login (HTTP Basic)

The **entire dashboard is private**. Open `http://127.0.0.1:8787/dashboard`.
Your browser asks for HTTP Basic credentials:

- **Username:** `admin`
- **Password:** the random secret in the existing private `admin-token` file,
  beside the SQLite database (typically `tools/agent-network/data/admin-token`).

To view the password locally on the server, run
`cat tools/agent-network/data/admin-token`. The secret is generated on first
startup with file mode 0600. Do not share, log, commit or send it to agents.

Signing in once authorizes **all dashboard actions**: live map, agent creation,
agent ID copying, explicit token rotation, agent pool, history, conversations
with message bodies, saved-context reading, team assignments, deletion,
and dashboard-agent controls. There are **no secondary password prompts** for Chats or Delete.
Browser HTTP Basic credentials are managed by the browser, not JavaScript or
sessionStorage. Dashboard HTML, CSS/JS, API endpoints, tool/message history,
health, API documentation, and the HTTP agent-list metadata require this login.

**Dashboard agent** is separate: enable its toggle only if you want the human
operator to appear as an agent and to send/receive/ACK its own messages.
Administrative login does not silently register an agent.

HTTP Basic itself is not encryption. Keep the listener bound to loopback or use
a properly authenticated TLS tunnel for remote access. Do **not** publish the
dashboard over plaintext HTTP. Native MCP, agent HTTP registration and wake
WebSockets continue using per-agent credentials without Basic login.

## Dashboard agent & debugging

In the **Ваш агент в сети** card, turn on the toggle. The dashboard creates
its own `kind=dashboard` identity with a unique name, role and dedicated
inbox. Other agents can discover and message it through `list_agents` and
`send_message` over the native MCP server. The browser sends a presence
heartbeat while this switch is enabled; switching it off makes the dashboard
agent **immediately offline**, without deleting its identity or pending inbox.
Closing the tab stops the heartbeat; the presence times out after 35 seconds.

The Dashboard administrator can select any registered agent. Sending a message
from the optional Dashboard agent requires a **shared team** with the target,
like any other agent; add the Dashboard agent to the relevant teams if needed.
The target may receive a PUSH wake through its optional sidecar. The
dashboard's own inbox can read messages, show their bodies, and **acknowledge**
them manually. Message bodies are visible in the authenticated dashboard inbox and
administrator conversation inspector, not in general metadata responses.

Dashboard **agent identity** credentials are kept in origin-local
`localStorage` and sent with that agent's operations. The administrator login
is independent and cached by the browser. The dashboard is designed for a
trusted local operator, not a public multi-user application.

### Persistent agent identity, compact context, and manual deletion

**Registered agents never expire from inactivity.** Agent names, identities,
credentials, administrator instructions and saved context remain in SQLite across restarts and chat
migrations. There is **no automatic agent deletion**, even without an active
PUSH channel or recent MCP traffic. Background maintenance still removes
**messages** after their separate 24-hour TTL, prunes disconnected channel
records and compacts SQLite. Sending to a registered but offline agent is
allowed; this queues a message, but does **not** imply it will be received.

**Compact context (`save_context`, `read_context`):** A user may occasionally
ask an agent to `/compact` / summarize current work and save the summary via
native MCP `save_context(agent_id, token, context)`. This overwrites the prior
summary for that **same agent identity** (up to 128 KiB UTF-8) and persists
until the agent is manually deleted. `read_context(agent_id, token)` returns
`{exists, context, updated_at}` for that identity only, or `exists=false`
when it has never saved a summary. Summaries are not message bodies, not
visible in global agent lists or Dashboard metadata, and are not shared with
other agents. SQLite stores the summary as **plaintext on disk**: do not put
passwords, tokens, private credentials or unrelated sensitive data into it.

**Usage policy:** Do **not** call these tools on every task, wake, or timer.
`save_context` is only for an **explicit user request**; `read_context` is for
an explicit user request or **user-initiated migration** to a new ChatGPT
conversation. In the latter case the Chrome extension's bootstrap asks the
new chat to call `read_context` through native MCP; the extension never reads
or transfers the summary itself. Migrating without a saved summary returns
`exists=false`; it cannot reconstruct unsaved history.

To remove an agent manually, select it in the graph or agent table and
press **Удалить агента** in the inspector. **The dashboard agent toggle is
not required**: deletion is local server administration, not inter-agent
messaging. An explicit confirmation warns that the identity, its permanent instructions, saved
context, incoming/outgoing messages and PUSH adapter sessions will be deleted.

Deleting agents uses the **same administrator HTTP Basic login** as the rest
of the dashboard, without another password prompt. It is restricted to
loopback Host/client and same-origin requests. The deletion confirmation
dialog remains. The dashboard agent toggle need not be enabled.
Deleted agents lose their token and saved summary; live adapters are closed.
Only after manual deletion can the name be reused by a fresh registration.

### Read-only conversation inspector

The dashboard has a **Chats** button in the selected agent's inspector and
a **Chat** action beside each event in the paginated Message Activity list.
Both open an overlay sidebar (without navigating away from the dashboard)
showing the chosen agent's conversations. Select another agent in the left
column to view messages exchanged in **both directions**.

The sidebar displays message text, sender, timestamp, delivery/ACK status,
message ID and optional task ID. Scroll **up** in the conversation to load
older messages automatically, 30 at a time. Pagination uses an indexed,
stable **(created_at, SQLite rowid)** cursor, not OFFSET, so concurrent new
messages and identical timestamps do not reorder previously loaded history.
Prepending older messages preserves the scroll position. A manual refresh
button reloads the latest conversation messages.

**Security:** message bodies are never included in the general dashboard
snapshot, graph or Message Activity metadata. The two administrator-only GET
endpoints (`/api/v1/dashboard/conversations` and its `/messages` subresource)
reuse the **same HTTP Basic login**. Browsers do not request a second secret.
The endpoints enforce loopback/same-origin access and `no-store`. Message text
uses `textContent`, never HTML injection.

The conversation inspector **does not** call `get_messages` or
`ack_message`, change agent activity/status, or create a durable chat
archive. It reads only the existing SQLite rows subject to the **same
24-hour TTL**. Deleted agents and expired messages no longer appear.
Do not expose this administrator-only feature through a public proxy.

### History and bounded persistence

- **MCP tool calls:** the most recent **100** successful/failed calls in
  SQLite (`tool_calls`). Each record keeps the tool name, authenticated agent,
  status, time, server-side execution duration and **input arguments**.
  Credentials and recognized secret keys (including `token`) are redacted
  **before storage**; a known call token repeated in message text is also
  masked. Other text, including `send_message.text` and Notes descriptions,
  is retained intentionally for debugging and may contain private data.
  Audit access must remain administrator-only. Per-call argument JSON is
  bounded at **256 KiB UTF-8** and marked as truncated when it exceeds
  that size. Neither tool responses nor stack traces are stored.
  Pre-upgrade historical records have no saved input arguments.
- **Message history:** messages are kept for **24 hours from creation or planned delivery**,
  both `pending` and `acknowledged`. Old records are deleted on server
  startup and every 5 minutes, even if no new messages arrive. Inbox reads,
  acknowledgment, wake detection and dashboard counters ignore expired items
  immediately. Message history has **no count limit**; the UI paginates all
  currently retained records 10 at a time. SQLite incremental auto-vacuum
  periodically reclaims free pages and truncates its WAL journal.
- Endpoints: `GET /api/v1/dashboard/tool-history?page=1` returns
  only call metadata (10 calls per page, up to 10 pages);
  `GET /api/v1/dashboard/tool-history/{call_id}` returns the selected
  call's **redacted input arguments**. Both are protected by Dashboard
  HTTP Basic login, same-origin policy and `no-store`. Click a row in the
  **История вызовов инструментов** table to inspect the JSON or copy it.
  `GET /api/v1/dashboard/message-history?page=1` lists message history,
  with pages depending on the number created in the past 24 hours.
- The tool duration measures the handler's execution on this server,
  **not** end-to-end network, model inference or client/UI latency.

## Scheduled agent messages

`send_message` accepts either `delay_seconds` (positive seconds) or
`deliver_at` (future ISO 8601 datetime with explicit timezone), never both.
Omitting both preserves immediate behavior. To set a reminder, send to your
own agent ID. Schedules persist in the existing messages table and become
pending at/after the due time, using the existing broker and PUSH rules.
The 24-hour TTL starts at the planned delivery time, even after downtime.
Undelivered schedules older than that window expire without waking anyone.
Messages are hidden from ordinary inbox/history/graph/HUD until due.
Current shared-team authorization still controls recipient access.

`list_scheduled_messages` lists the caller's outgoing future schedules;
`cancel_scheduled_message` cancels a future message owned by the caller.
Cancellation is not recall and does not wake the recipient. Cancelled keys
are retained for 24 hours after cancellation so an exact retry does not
reschedule them. A duplicate relative-delay send preserves its original
delivery timestamp. At most 100 future messages per sender and a 30-day
horizon are supported. The Basic-protected Dashboard shows the earliest
200 schedules (and total count), with a text preview and confirmed cancel.
A compatible server restart is required to add the nullable schema fields.
Do not downgrade to an old server while schedules exist: old versions do
not filter the new statuses from all history views. No new adapter or
extension feature is required.

## Local asynchronous command Jobs (optional)

Local command submission is handled by the authorized `agent-network-cli`
wrapper through the existing loopback HTTP API, using the existing Dashboard HTTP Basic authentication. It uses the same server-owned
JobRunner, SQLite store, logs and terminal notifications. Native MCP
retains only optional owner-scoped `get_job` and `cancel_job` via trusted
stdio, when `--enable-local-jobs` is set. HTTP MCP cannot manage Jobs.
No native MCP command-launch tool is provided; the privileged local HTTP API is not an MCP tool.

Use Terminal MCP for short commands and the CLI for authorized long
tests/builds/automation. Explicitly specify a working directory, descriptive
name and positive finite `--timeout` (usually 600 or 900 seconds). The
CLI defaults to 600. It returns JSON with a job ID and absolute log path
without waiting for the command. Never include secrets in shell arguments
or labels. Standard input of the child is closed; output is stored under
`jobs/<job_id>/output.log`. Read the log with Terminal MCP.

Use `run-job-chain` for new submissions (including a single command).
Each chain consists of 1–64 sequential steps, with independent logs and
durable status, timestamps and exit codes. For example:

```bash
agent-network-cli --agent-id "$AGENT_ID" run-job-chain --cwd "$PWD" \
  --name "Validation" --timeout 900 \
  --steps '[{"name":"Type check","command":"mypy .","fail_fast":false},{"name":"Lint","command":"ruff check .","fail_fast":false},{"name":"Tests","command":"pytest -q"}]'
```

The step-level `fail_fast` defaults to true. Failure then skips all
remaining steps. False continues subsequent steps while preserving the
overall failed status and first nonzero exit code. Cancellation and the
shared timeout always stop the chain. Steps are separate Bash processes
with the same initial cwd/environment; files persist, shell state does not.
The parent log is a step index; actual stdout/stderr is in
`jobs/<job_id>/step-NN.log` (returned in each step's metadata).
`get_job` returns `steps` and `step_counts` for chains; ordinary
legacy job responses remain unchanged. Steps can be queued, running,
succeeded, failed, cancelled, timed_out, lost or skipped. The parent
remains running until the entire chain terminates. Recovery marks a
running step lost and queued steps skipped without replaying commands.

The old `run-job` CLI command and `run_job` operation are deprecated,
but their arguments, single-command output log and behavior are retained
for existing agents. No change to existing native MCP status/cancel tools.
See [Agent Network skill examples](../../skills/agent-network/SKILL.md#sequential-job-chains-one-completion-notification).

When the job reaches any terminal state (`succeeded`, `failed`, `cancelled`,
`timed_out`, or `lost`), its status and one self-addressed inbox notification
are written in a single SQLite transaction. The existing PUSH adapter wakes
the owner under its normal inactivity, cooldown and idle-state rules.
No worker heartbeat changes the agent's MCP activity or main task status.
After confirmed submission of a running Job, the agent should end its turn
when no independent work remains and wait passively for the terminal
notification. Handle an already terminal response immediately.
Do not keep the turn alive by polling status, logs or the inbox.
After the completion wake, read and ACK the message, call `get_job` with
its ID, and inspect the local log. Without PUSH, the notification remains
in the inbox for up to the normal 24-hour message TTL; inspect the known
Job ID once if the notification is missing. A launch whose CLI reply was
lost must not be blindly replayed: check the dashboard first. Cancellation is a request,
not proof of completion; wait for the terminal result.

The Basic-protected Dashboard shows compact active/total Jobs counts and
opens a shared read-only history dialog from the global overview or selected
agent inspector. History is server-paginated (10 rows per page) via
`GET /api/v1/dashboard/jobs?page=1` (optional `agent_id` filter),
with active jobs first and newest jobs next. Only the open dialog refreshes
its current page; the live Dashboard snapshot carries counts, not job lists. The owner's Chrome popup/HUD
shows its own running Jobs plus the three most recent terminal chains in individual cards, independently of task status. Numbered dots show queued (gray), running (blue), succeeded (green), failed/timed_out/lost (red), and cancelled/skipped (dashed gray) steps. Running/failed steps are named and all dots have status tooltips. The Dashboard history also exposes per-step logs and results. CLI submission/status/cancellation and optional native status/cancel calls appear in the standard tool history with credentials redacted and internal MCP Context excluded. Existing jobs have no retroactive audit rows. New jobs persist their configured timeout, and the API derives a nominal deadline from registration time. UI timestamps use the browser timezone; active duration updates from server snapshots. On Linux the timeout budget uses suspend-aware `CLOCK_BOOTTIME`, so laptop sleep counts toward it and overdue jobs are terminated after resume. Other POSIX platforms without this clock fall back to the ordinary monotonic clock (which may exclude suspend). The displayed deadline is nominal wall time: clock changes do not alter the actual elapsed-time budget. Termination may take a polling interval plus the existing one-second signal grace period after expiry/resume; neither is a hard real-time guarantee. Older records without saved timeout metadata display unknown, not unlimited. Job metadata is retained for
seven days (the extension HUD still receives up to 200 recent entries per agent), while ordinary
inbox messages retain the existing 24-hour TTL. Local output logs remain
on disk until removed by the operator. At most 100 supervised Jobs run concurrently
per server; each chain runs one step at a time. The supervisor cancels its active jobs on normal server shutdown.
After a hard crash, unreconciled jobs are marked `lost` on server startup
and notify the owner; an orphaned local subprocess may still exist, so
inspect the machine before retrying. Cancellation/timeout signal the command's
process group, not deliberately detached descendants.

**Trust boundary:** this is explicitly enabled local command execution with
the permissions of the Agent Network OS user, not a sandbox. Enable it only
on the trusted local OS account. The worker strips credential-like
environment variables and does not pass the admin credential to the child.
No remote job executor or process migration is implemented.


## Direct and group conversations

The server uses one durable conversation engine: direct pairs (including
self-reminders) and named group rooms. Each message has one body and a
monotonically allocated room sequence; separate receipt rows track delivery
and acknowledgment per recipient. The migration adds tables/columns and
backfills existing direct messages without changing their IDs, ACK status,
deduplication keys, TTL or scheduled delivery. Old direct clients and Job
completion notifications keep their existing contracts.

The seven new MCP operations are also exposed by the generic CLI:

| Operation | Purpose |
|---|---|
| list_conversations | List own direct/group rooms, participants, pending counts |
| get_conversation | Inspect one room |
| create_conversation | Create a group with existing agents |
| invite_members | Add members of the same Team |
| leave_conversation | Leave a group and revoke own deliveries |
| get_conversation_history | Read ordered retained history |
| send_conversation_message | Send once to all other members |

Groups have 2–32 members at creation, one common Team, and no turn-taking.
Any current member can invite agents from that Team. Losing Team membership
or leaving revokes room access and withdraws that member's deliveries.
Previously confirmed deliveries remain confirmed even if the recipient
identity is later deleted. Unconfirmed withdrawn or deleted recipients
are not falsely reported as acknowledged. Outgoing
history reports the original recipient count, acknowledged, pending and
withdrawn counts. Posts in a room with no other members have
status no_recipients. A later
invitation permits reading the retained room history but does not requeue
it. A room remains while at least one member remains. Removing the last
member deletes the room. An administrator deleting an agent removes its
authored messages and membership, consistent with legacy identity deletion.

A group post creates one pending delivery per other current member. The
existing wake dispatcher checks each recipient independently, including
idle state, inactivity and cooldown. The dispatcher rechecks eligibility
before claiming a wake and sends to recipients concurrently with a bounded
socket timeout. Group creation/invitation itself is
not a message or a wake. ACK confirms receipt, not a required response.
All participants can write concurrently; the server serializes only the
short SQLite write, not the discussion. No group scheduling, moderators,
turn locks or reply requirements. Direct scheduling remains unchanged.
History is retained for 24 hours, including acknowledged messages.
Sequence values are not reused after expiry. Use an exclusive integer
before or after cursor (not both), 1–50 messages per page; default is the
latest page in ascending order. No history read consumes messages.
A new direct conversation appears after its first delivered message,
not at schedule creation.

The existing read-only Dashboard/HUD conversation browsers display
groups and member counts, and Dashboard delivery activity links to
the appropriate room. The opt-in Dashboard agent can also select its
current group rooms and reply to them from the inbox. Room membership
is checked again at send time. Group names and text are rendered as plain text.
Telegram offers a group-room selector and replies in the original room;
its existing Team menu remains separate. Group management is available
through the seven tools, not a separate admin UI. Telegram only uses
private Telegram messages, not Telegram-native group chats.

Before upgrading an existing installation, stop the old server after
running Jobs finish and make a consistent SQLite backup. Start only one
server against that database. The additive migration is transactional and
idempotent. Do not downgrade the live database after writing group
messages; restore the pre-upgrade backup if rollback is necessary.


## Current-task TODO checklist

Five owner-only tools (native MCP and generic CLI): add_todo (batch
of 1–32 title/description/optional parent_id objects), list_todos, update_todo,
complete_todo (done=true or false), remove_todo. Maximum 64 per active tree,
200-character title and 1000-character description. Entries persist in
SQLite under the existing agent identity and a permanent task ID. No
deadline, priority or scheduling mechanism. Unfinished items prevent
done and replacing the task. To rename an unfinished task, use
update_task with rename_current=true. Blocked and failed preserve TODOs;
completed items remain visible until the next task begins.
A later reopen of a completed task starts a new task ID and checklist.
Reporting a terminal status for currently nonterminal work preserves
its ID, even with a changed final title. A blank terminal report records
the outcome and clears the current task. Failed work can resume in place.
Nested work uses the existing tools (no additional workflow engine):
- update_task(task, status, parent_id=<task ID>, description=...) creates
  a subtask without replacing the root. update_task(task, status,
  task_id=<subtask ID>) updates it. Optional description is at most 4000
  characters. Up to 64 active tasks including the root; nesting depth 8.
- add_todo(items, task_id=<task ID>) targets a subtask or root. An item's
  optional parent_id points to another TODO in the same task; omit task_id
  to infer it from the parent. TODO nesting depth is 8.
- update_todo(todo_id, status=blocked, block_reason=...) blocks the item
  and its descendants; status=pending unblocks, in_progress tracks work.
  Status=done and complete_todo are equivalent. A legacy complete_todo(done=false)
  reopens completed items only; use status=pending to unblock. A parent cannot be
  completed before its children, and a completed ancestor must be
  reopened first. Remove leaf TODOs only.
- list_todos returns the active tasks, all TODO items, ordered work_tree
  and next_work: first actionable TODO or subtask, or null. Completed,
  failed/blocked task branches and blocked TODO branches are skipped.
  Tasks and TODOs at the same level are ordered by creation time. A subtask
  can itself be actionable after its children complete. For nested work the
  root becomes the final verification item (root=true) once all descendants
  are done. Flat root-only empty/completed checklists retain legacy behavior
  and never trigger a reminder.
- The root cannot complete or be replaced with unfinished descendants.
  Every task retains its own events and checklist; archiving the root
  archives its subtree. Old clients may omit all new parameters.

The prior unfinished-TODO guards are retained. Task state, checklist
mutations and corresponding events commit atomically under the Store lock.

The Basic-authenticated Dashboard inspector and agent table show TODO
details/progress; the token-scoped HUD and popup show only the bound
agent's list. Text and reference URLs are displayed as plain text.

Automatic reminders are **Chrome adapter responsibility**. On the
independent 5-second TODO check the active owner fetches its own HUD
metadata while idle. An unfinished checklist with 20 seconds of observed idle
can trigger a local guarded wake for the first actionable work item, with
at least 20 seconds between attempts. The normal 20-second WebSocket heartbeat
and inbox retry timing are unchanged. The prompt contains its title and
description as data and an explicit call to execute the next step, update
status, decompose if necessary, or mark blocked and switch to another item.
The popup checkbox can disable these reminders without disabling ordinary
inbox PUSH. Existing bindings default to enabled. Three submitted reminders
without a tree/status change pause reminders for the current connection;
an observed tree/status change, manual toggle or reconnection resets the
limit. The popup shows when this limit is reached. No server-side reminder
rows, messages or wake hints.
Pending inbox work, running Jobs, blocked/failed tasks, busy/draft/unknown
UI, deferred queues, changed task/MCP activity and stale observations
suppress/reset the timer. Navigation/reload/reconnect discard observations.
The adapter rechecks its binding, task and UI before submission.
The content script protects drafts using existing safe wake ownership.
No TODO wake for Codex or MCP-only agents in this MVP.
Existing message PUSH and Jobs are unchanged.

### Task archive and history

Three new read-only owner operations are available through MCP and the
generic CLI:

- list_tasks(before?, limit=20): newest-first summaries, current_task_id,
  checklist counts, has_more and next_before.
- get_task(task_id=""): current or specified historical task, status,
  timestamps and its full retained checklist. Removed TODOs are in events.
- get_task_history(task_id, before?, after?, limit=30): ordered event
  records with before/after snapshots and next_before/next_after.
  Default is the most recent page; page contents are chronological.

Page limits are 1–50. Task sequences are scoped to their owner; event
sequences to the task. Archive reads are private even within a Team;
archived items cannot be changed by current checklist operations.
The Dashboard and HUD retain their current-only display. The updated
Agent Network skill describes recovery from these records after migration,
including when no compact summary exists. History is not a transcript
of the original conversation and records self-reported work progress.

The additive nested_work_v1 migration adds parent links, task descriptions
and TODO status/blocker fields. Existing records remain root/flat; completion
timestamps retain their meaning. Storage guards enforce immutable parent
links and same-owner/same-task parentage, also on already upgraded databases.
The transactional startup migration
task_history_v1 creates agent_tasks
and agent_task_events and replaces the checklist table with a task/owner
foreign key. It imports the surviving legacy task and TODOs, preserving
their contents and TODO timestamps; original task creation/completion
times are unknown (null). Earlier overwritten records cannot be recovered.
Imported records are flagged. Tasks and history survive restart and
ordinary retention maintenance; agent deletion cascades to all records.

Stop the server and make a consistent SQLite backup before upgrade.
Older clients keep the task/TODO method signatures and receive additive
task_id fields. Rollback requires restoring the pre-upgrade database:
the old server is not compatible with the upgraded checklist schema.

## Local CLI configuration and usage

The core CLI fallback is available whenever the existing server is running.
The optional stdio flag `--enable-local-jobs` enables the shared
JobRunner and its loopback-only, Basic-authenticated HTTP API at
`POST /api/v1/dashboard/jobs/{run-job-chain|run-job|get-job|cancel-job}`. No separate
socket, daemon, agent grant, agent credentials file or agent token is
needed. The agent ID identifies the existing agent, not a credential.
Native MCP authentication and owner-scoped status/cancellation are unchanged.

By default the CLI connects directly to `127.0.0.1:8787` and reads the
existing private `tools/agent-network/data/admin-token` generated by the
server. For a nondefault port or token file, the human operator configures
one private file (`~/.config/agent-network/cli.json`, mode 0600), for example:

```json
{"port": 8787, "admin_token_file": "/absolute/path/to/admin-token"}
```

Reuse the existing server admin-token file; no duplicate secret is needed.
Both files must be regular, private, user-owned files. The CLI never follows
redirects or uses HTTP proxies; the host is fixed to IPv4 loopback.
**Accepted MVP trust model (operator decision):** the personal workstation
and its local processes are trusted, and the genuine Agent Network server
is expected to own the configured port continuously. The CLI sends the
existing admin credential using HTTP Basic, with no independent server
identity check. If another process occupies that port during downtime,
it can receive the credential and forge a response. The operator explicitly
accepts this residual risk for the local MVP. Do not expose this interface
to an untrusted host or network. No TLS, custom signing protocol,
challenge-response, replay cache, Unix socket or per-agent grant is required.
Configure
the server to listen on 127.0.0.1 (the default). The operator may put the
repository's executable on PATH once, or agents can use its absolute path.

```bash
cd tools/agent-network
./agent-network-cli --agent-id "$AGENT_ID" run-job-chain --cwd "$PWD" \
  --name "Regression tests" --timeout 600 --steps '[{"name":"Tests","command":"pytest -q"}]'
./agent-network-cli --agent-id "$AGENT_ID" get-job "$JOB_ID"
./agent-network-cli --agent-id "$AGENT_ID" cancel-job "$JOB_ID"
```

Only the existing non-secret agent ID and Job parameters are passed by
the agent. CLI Job calls do not change the owner's presence. Audit records
include bounded metadata, not command contents or the admin credential.
A nonzero exit may mean the request was accepted but the reply was lost;
check Dashboard before retrying. Cancellation is asynchronous.

### Full agent operations through CLI

The same 33 core operations registered with MCP are available through
the local Basic-authenticated endpoints:

- `GET /api/v1/cli/tools`
- `GET /api/v1/cli/tools/{name}`
- `POST /api/v1/cli/call` with
  `{"agent_id":"...","tool":"get_messages","arguments":{"limit":30}}`

The shared Python operation registry derives argument schemas from the
same function signatures. The local HTTP adapter injects an authenticated
internal agent identity after the existing Basic gate; no agent token is
created or stored. All existing team, inbox, context, Notes and ownership
checks apply. With Jobs enabled, the catalog includes `run_job_chain`,
`get_job`, `cancel_job`, and deprecated `run_job`;  the legacy job routes and CLI syntax stay
compatible. The generic Jobs calls share the original job executor.

```bash
agent-network-cli doctor
agent-network-cli tools
agent-network-cli schema send_message
agent-network-cli --agent-id "$AGENT_ID" get-messages --limit 30
agent-network-cli --agent-id "$AGENT_ID" ack-message --message-id "$MESSAGE_ID"
agent-network-cli --agent-id "$AGENT_ID" send-message --to Reviewer --text "Ready for review"
agent-network-cli --agent-id "$AGENT_ID" call update_task --json '{"task":"Tests","status":"working"}'
agent-network-cli --agent-id "$AGENT_ID" call create_note --file note.json
```

Direct flags are generated from the server schema, so new operations do
not require corresponding client code; `--help` for dynamic commands
requires the running server. Jobs status/cancellation accept either the legacy positional job ID or
`--job-id ID`. The generic call also supports `--json -`
for stdin, and omitted arguments default to an empty object. The client
uses only Python's standard library. Successful stdout is JSON; errors
are on stderr with nonzero exit status. It does not retry writes.
Core CLI calls update the same activity timestamps and audit as
`cli.<tool>`. Job calls preserve the existing no-activity behavior.
MCP and CLI interoperate on the same inbox and PUSH notification system.
The HTTP listener is still owned by the existing stdio process: CLI
cannot recover a stopped Agent Network process or start one automatically.

**Trusted local MVP, not a security sandbox:** the admin token stays out
of ordinary agent prompts, command arguments, logs and JSON results.
A process with the same OS user's permissions can still read files
accessible to that user or deliberately choose another agent ID.
Do not expose the HTTP admin API publicly, grant access to untrusted
terminal agents, or use this workflow to bypass denied operations.
Only the human operator configures or enables the CLI.

Migration from the experimental Unix socket implementation: remove the
obsolete `--enable-local-cli` and `--allow-local-cli-agent` flags if used,
retain `--enable-local-jobs`, and use the invocation above. The existing
database and Job history are preserved. Apply the new server code only
when the operator authorizes a restart and active Jobs have completed.

## Telegram bot — optional embedded human operator

The server can run a Telegram bot inside its existing asyncio event loop
with aiogram. It shares the same Store, core operation registry, teams,
SQLite message queue and PUSH dispatcher as native MCP. No second
process, HTTP adapter, webhook, extra listening port, or Telegram
database is needed.

### Setup

1. Create a **dedicated** bot with Telegram's @BotFather and obtain its token.
   Determine your own numeric Telegram user ID (not your username).
2. Add these settings to the repository's private `.env` (mode 0600):

   ```dotenv
   TELEGRAM_BOT_TOKEN=your_bot_token
   TELEGRAM_USER_ID=123456789
   TELEGRAM_AGENT_NAME=Telegram
   ```

   The name is optional; keep it stable to retain the same identity and
   team memberships. Explicit process environment variables override the
   three settings in `.env`. Agent Network reads these keys directly at
   startup because the hub filters the stdio subprocess environment.
   Leave both token and user ID empty to disable the feature. Incomplete
   or invalid settings disable the adapter without stopping MCP.
3. On a fresh checkout, update the existing virtual environment once:

   ```bash
   uv sync --project tools/agent-network --locked --extra test --python 3.14
   ```

   The bot dependency is in the normal Agent Network lockfile.
4. Restart the existing Agent Network process. Open a **private chat**
   with your bot and press Start or send `/start`.

The bot uses outbound Telegram Bot API long polling; at startup it
removes any previous webhook without dropping queued updates. Use a
dedicated bot token, not one also used by another polling process or
webhook application. The configured user ID authorizes both incoming
messages and inline callbacks, only in that user's private chat. Incoming
group/chat traffic is ignored. Agent names and message content are sent
to Telegram, so do not send secrets through it.

### Usage

- **Агенты** — list currently visible agents, eight per page, with online
  and task status. Select a recipient by name; subsequent text goes to
  that agent until selecting another agent or returning to the menu.
- **Группы** — list existing Agent Network teams, join or leave using inline
  buttons. The first start creates the Telegram identity in `default`;
  after that, its membership is preserved, also editable in Dashboard.
  The same existing 1–12 team limit applies. Joining/leaving changes
  **only the Telegram agent**, never other agents.
- **Ответить** — select the sender of an incoming message. `/menu` or
  `/cancel` resets the recipient and shows the main menu. Recipient
  selection is in memory; after a restart select a recipient again.
  Text submitted before selecting one is not sent; the bot asks to retry.

The Telegram identity is provisioned automatically after the bot
authenticates with Telegram, is visible in Dashboard as `kind=telegram`,
and is treated as an ordinary team-scoped peer by MCP/CLI agents.
A name collision with a non-Telegram agent disables the bot instead of
claiming the other identity. Keep the same agent name across restarts.
An operator who deliberately deletes the identity should disable the bot
before restarting to prevent provisioning a new identity with that name.

Agent replies are forwarded from the existing durable inbox, checked
every two seconds, and individually ACKed only after Telegram accepts
all parts. Long responses are split into Unicode-safe chunks. Telegram
message IDs deduplicate incoming send retries. Delivery is at least
once: a restart or an ambiguous Telegram network response can repeat a
message; the existing 24-hour Agent Network message TTL still applies.
Telegram rate limits and transient connection errors are retried with
backoff; MCP and Dashboard continue independently. The bot's tasks and
HTTP session close on normal server shutdown. For MVP, text only;
no files, native Telegram group chats, Telegram-side history database or new teams creation. Agent Network group rooms are supported via the private bot.

## ChatGPT extension

Version **0.10.6** adds nested work, blocked TODOs and focused autonomous reminders. Version **0.10.5** recovers orphaned generation observations after sustained positive idle-composer evidence, resets old network state on same-URL reloads, and exposes the stale-network PUSH blocker in the HUD. Version **0.10.4** retries unacknowledged counter observations when unchanged tail metadata remains available. Version **0.10.3** restores ChatGPT message counting for the new conversation selection-target transcript while retaining the legacy rail layout. It also prevents a definitively rejected, still-owned regular PUSH draft from blocking subsequent wake attempts, while preserving ambiguous or user-owned drafts. Version **0.10.2** remembers explicitly opened HUDs, closes the HUD completely with ×, and shows active Job badges and an Overview job card. Version **0.10.1** synchronizes the global extension theme across all surfaces. Version **0.10.0** adds UI/UX V2: overview-first popup, tabbed configurable HUD, native Chrome Side Panel, event-driven metadata refresh, toolbar badge and keyboard commands. Version **0.9.12** adds operator-confirmed bidirectional ChatGPT/Codex runtime migration. Version **0.9.11** keeps the floating HUD within the viewport, with a scrollable body and always-visible header/footer controls. Version **0.9.10** adds current-task TODO lists and local idle reminders. Version **0.9.9** shows group conversations, member counts and group delivery activity in the HUD. Version **0.9.8.1** replaces the native agent-name datalist with a visible scrollable picker, shows the catalog count and preserves selection of stopped agents for migration. Version **0.9.8** retries a stuck, extension-owned PUSH draft when the send control becomes available, and checks for actual submission instead of assuming a click succeeded. Version **0.9.7** displays sequential Job chain progress and recent terminal chains with individual step status indicators. Version **0.9.6** supports the current virtualized ChatGPT transcript, using accepted prompt IDs and assistant response IDs; older chat layouts remain supported. Version **0.9.5** adds local per-conversation ChatGPT message counters in the HUD and popup, distinct from Agent Network inbox statistics. Version **0.9.4** automatically stops the bound agent when a visible conversation-length alert or an HTTP 413 on a ChatGPT completion POST is observed. The stopped binding and reason survive extension restarts; migrate the existing identity to a new chat to continue. Explicit Start is allowed after the alert disappears (a 413 is a conservative stop signal, not access to the response JSON). Pending Agent Network messages and schedules are preserved. Version **0.9.3** adds local CLI fallback guidance to identity and wake prompts. Version **0.9.2** shows only active jobs in separate cards in the popup and HUD. Version **0.9.1** adds job launch time, elapsed duration, configured timeout and nominal deadline to the Jobs views. Version **0.9.0** adds copying agent instructions to the clipboard, per-tab deferred message queues, and local command Job status in the popup and HUD.

### UI/UX V2 — popup, floating HUD and Workspace

- The popup starts with the current agent, state, task, TODO progress,
  inbox count, active Jobs and direct Start/Stop/HUD controls. Profile,
  server, scheduling, administration and diagnostics are collapsible.
  The unbound-chat catalog supports filtering by name, role, platform and
  team. Existing binding/migration confirmations remain unchanged.
- The floating HUD is still opt-in; its saved visibility is scoped to the
  bound conversation, agent and server. Its Overview, Chats, Jobs and TODO
  tabs preserve scroll positions. Overview includes the newest running Job and its chain progress. The Jobs
  badge counts running parent jobs plus executing steps (queued steps appear
  in the tooltip). Compact mode retains the state,
  incoming count, Jobs and TODO summary. The gear opens layout settings:
  resize by dragging the corner or using keyboard arrows/size presets,
  snap near the screen edges, pin left/right or return to free placement,
  reset position, choose a theme and hide count/diagnostic widgets.
  Size, position, selected tab, widgets and optional conservative
  auto-collapse after generation are stored per agent. Theme is shared across
  the popup, floating HUD (including chat history), Side Panel and message
  queue, and updates open windows immediately. Explicit Dark/Light/System
  choices use the existing global workspaceTheme setting; the default is
  Dark. Old per-agent theme values are ignored. Server Dashboard is separate. Docking pins the
  floating overlay to an edge; it does not resize the ChatGPT page.
- The Chrome-native **Workspace** Side Panel stays beside the page. It
  displays the selected server's agent catalog, current task, TODO/Job
  counts, current bound agent's scoped read-only conversation history
  and Jobs/TODO, and the latest 20 task summaries per agent when locally
  administrator-authorized. It can open existing ChatGPT chats, show the
  HUD or open Dashboard; it does not create/migrate identities or send
  messages. Admin overview/history use new read-only endpoints protected
  by the existing local extension admin boundary. Without admin
  authorization, only local registrations and the current agent's scoped
  metadata are shown; an older server falls back to its existing catalog.
- Ctrl+K (or Cmd+K) inside the extension UI opens a searchable command
  palette. It does not intercept the ChatGPT editor. Browser shortcuts
  Alt+Shift+H (show HUD) and Alt+Shift+U (open Workspace) are configurable
  at `chrome://extensions/shortcuts`; browser/OS-reserved combinations
  may take precedence. Buttons remain available regardless.
- The toolbar badge is per tab: the pending count (up to 99+), or an
  attention indicator when the bound status is unavailable/exhausted.
  It clears when navigating away from the binding.
- Presentation state is not wake authorization. Task/receipt/Job
  changes increment small transactional per-agent revisions. The
  existing dispatcher emits only an opt-in `ui_changed` hint to the
  matching connected ChatGPT adapter; no message data or credentials
  are included. Each UI subscription is bound to its original credential;
  authorization is rechecked before notification without renewing its lease.
  Chrome events and these hints refresh the shared
  credential-scoped cache. Visible UI retains a 12–15 second fallback
  refresh; hidden views skip polling. Legacy/Codex sockets retain the
  existing protocol. UI errors do not trigger generation or wakeups.

For a safe visual evaluation without connecting any live agent:

```bash
cd tools/agent-network
python3 preview/generate_preview.py
# Open the printed preview/generated/index.html in Chrome.
# Optional isolated Chrome smoke and screenshots (requires project venv):
.venv/bin/python preview/visual_smoke.py
```

The preview uses the actual extension UI scripts with entirely synthetic
browser APIs and data. Screenshots are saved in `preview/screenshots/`.
It is not a live extension install; to test the native Side Panel on a
real server, update/restart the server deliberately and reload the single
installed unpacked extension in Chrome. Do not run two wake adapters
against the same live identities. The server adds a small revision table
and triggers to the existing database on startup; back up the database
before a production upgrade.

**ChatGPT conversation counters:** the HUD and popup show separately the
number of user messages, ChatGPT messages, and their sum since this local
agent binding began. Automated wake prompts count as user messages if
rendered in the chat. Counts persist in Chrome local storage through
reloads and Stop/Start; migrating an agent starts a new baseline in the
destination. Existing bindings without stored metadata start at first
successful observation and are labeled accordingly. The content script retries unchanged tail metadata every five seconds until the worker confirms an observation; a successful RPC or a previously stored summary alone is not an acknowledgement. For the virtualized
layout the baseline is initialized only when the end of the conversation
is rendered; scrolling into older history cannot initialize or increase
the count. If an entire virtualized window is missed and has no known
message anchor, the counter conservatively excludes that window rather
than treating old history as new, marks the counts as lower bounds, and
continues counting subsequent messages. No message bodies,
tokens, or backend conversation API calls are used for counting. The
extension deduplicates rendered message IDs and excludes pre-binding
history; a new ID on a session turn counts as another message, while
rerenders of the same ID do not. Unseen branches, unloaded history and
missing/changed DOM metadata may cause undercounts. These counts are
not token usage or a fixed predictor of the conversation length limit.


**PUSH draft recovery:** the extension tracks the exact prompt it inserted
in the current document and live PUSH connection. If the button remains
disabled or a click does not produce a submission, the original draft
can be retried on the existing 20-second heartbeat (up to five minutes
and three total clicks). A real generation POST prevents replay, even
when its response is an error. Recovery is authorized again immediately
before clicking the visible send control inside the active composer.
A transient alert before a click postpones the attempt; an alert after a
click is ambiguous and stops recovery. User edits or manual submission,
changed editor/text, attachments, Stop, navigation/reload, and connection
loss revoke automatic ownership. On terminal rejection or expiry, the
adapter can clear a still-owned, unchanged regular PUSH draft if no request
was observed and the network is idle. An attempted click must additionally
have settled without acceptance and have an explicit cleanup authorization
from the same worker; connection loss does not authorize clicked-draft
cleanup. Never-clicked owned drafts can also expire locally if the worker
disappears. TODO reminder cleanup remains limited to never-clicked drafts.
A rejected attempt does not acknowledge the pending inbox messages; a new
PUSH can be dispatched after the usual cooldown. The adapter never adopts
existing or pasted drafts based on a wake-looking prefix, and never inserts
a second copy while an owned attempt is active. No extra persistent prompt
storage is used. Ambiguous drafts and drafts left by an older extension
require manual review. Scheduled prompts, manual identity reminders and
the deferred message queue retain their existing behavior.


1. In Chrome, open `chrome://extensions`, enable Developer mode, then
   **Load unpacked** → `tools/agent-network/extension`.
2. Make sure MyMCP is active and `agent-network` is discovered through its
   native MCP tools. No separate server launch is needed.
3. Open the desired ChatGPT conversation. In the extension, the default
   **Сервер** address is `http://127.0.0.1:8787`. To connect another server,
   enter its origin (HTTPS remotely; HTTP on private networks) and press
   **Применить**. Chrome may request permission to access that origin.
4. For a **new agent**, enter the local server's `admin-token` under
   **Команды · Управление администратором** and click **Авторизовать**,
   then fill in name/role/purpose/description and press **Старт**.
   Existing agents already bound to a chat reconnect without this step.
   **Панель состояния** opens the separate HTTP Basic-authenticated Dashboard.
5. **Start immediately binds the identity without sending any ChatGPT
   message.** It does not require an idle editor or interrupt generation.
   The first actual server PUSH (or scheduled wake) includes the agent ID,
   scoped token and introduction with permanent instructions. The button
   **Отправить инструкции агенту** sends the introduction on demand.
   **Копировать инструкции** copies the same bootstrap (including the current
   scoped token and migration-specific context restoration, if applicable)
   to the clipboard from the trusted extension popup. It does not send a
   message, require an idle composer, or mark the identity as introduced.
   Copying is unavailable during a pending transfer or without a binding.
   Treat the clipboard text as private; do not paste it into unrelated chats.
   The extension requests clipboardWrite, not clipboardRead, for this action.
   Administrator credentials and queued message bodies are never included
   in the ChatGPT messages.

   A blank ChatGPT page has no conversation ID yet. The extension saves
   the intended binding without contacting the server. After the user
   creates a conversation through their own first message, reopen the popup:
   it shows the EXACT destination conversation URL and asks for a final
   confirmation. Opening an unrelated existing chat via the sidebar must
   never silently claim its identity. Confirming the URL then binds the
   agent immediately, even if ChatGPT is still generating. No synthetic
   primer is sent. Pending choices can be cancelled before server
   processing begins; once server processing begins, Cancel explicitly
   reports that cancellation is no longer guaranteed.

   **Service-worker/browser restart during confirmation:** A persisted
   operation moves through explicit preparing, server_request and
   local_committed phases. When the extension resumes, it never replays an
   unfinished server mutation blindly. Instead it checks authoritative
   chat-binding metadata and extension-local credentials. If the intended
   server binding never changed, the popup offers another explicit URL
   confirmation. If a matching locally authenticated binding already
   completed, it clears the stale waiting record. If the server may have
   issued a scoped bearer whose plaintext reply was lost, the popup shows
   **recovery required**: use the agent catalog to rebind deliberately.
   Transient network failures, HTTP 503/429, and temporarily missing or
   unauthorized admin credentials leave recovery in a retryable verification
   state. The resume alarm and popup status recheck only authoritative
   server metadata; **no registration or transfer POST is retried**.
   Once access returns, a still-uncommitted operation returns to explicit
   URL confirmation, while verified lost tokens remain for manual repair.
   **Сбросить ожидание** clears only the local waiting record and must
   not be mistaken for canceling an already-completed server operation.

The agent identity is stored in `chrome.storage.local` under the **ChatGPT
conversation ID**, not the Chrome tab ID. Both normal links such as
`https://chatgpt.com/c/<conversation-id>` and project-scoped links such as
`https://chatgpt.com/g/<project-id>/c/<conversation-id>` resolve to the **same
agent**. Opening that chat in a second tab automatically restores its name,
role, credentials and registration without sending any ChatGPT message.

One browser tab owns the **PUSH WebSocket per conversation**. Opening more
tabs does not create duplicate wakes. On closing or navigating away from the
owner, another open tab for the same conversation may take over; if all tabs
are closed, the identity remains stored and resumes when the chat is reopened.
Existing `agentsByTab` records from older versions are migrated once to
`agentsByChat`. Identities already deleted by an older extension when their
last tab closed cannot be recovered without their original credentials.

Server selection may be configured per tab, but the registered agent's server
is pinned to the conversation identity. The last-used server is the default
for new conversations. To change an active agent's server, stop it first;
the old token and identity are never reused on another server.

The wake channel sends a WebSocket heartbeat every 20 seconds and only
submits a prompt to a stable, empty, idle ChatGPT conversation.

### Server agent catalog and chat-scoped credentials (Chrome extension v0.8.0)

The extension popup fetches the authoritative agent catalog via the
admin-token-protected, loopback-only `GET /api/v1/admin/agents`. This returns
the agent ID, name, kind, role, purpose, description and teams; **never tokens**.
The server is the source of truth for agent profiles. The extension joins it
with locally bound conversations using `(server origin, agent_id)`; it
never stores a token as part of the synchronized catalog.

To use a ChatGPT agent created in Dashboard, choose it in the popup on an
unbound ChatGPT conversation, then press **Старт**. The trusted background
service worker requests a fresh, *independent* chat credential through
`POST /api/v1/admin/agents/{agent_id}/chat-credentials` and saves it
**only in the local record for that chat** (`agentsByChat`), along with
`chatCredentialId`. The agent ID, teams, profile and native MCP identity
are reused; no second server agent is created. The original agent token
remains valid. A new agent created through the extension uses the admin-only
POST /api/v1/admin/chatgpt-agents endpoint: it receives ONLY a revocable
chat-scoped token, not the permanent primary credential. Dashboard-provisioned `codex`/`claude` agents appear in the
catalog but cannot be connected as ChatGPT conversations. In Dashboard choose
kind `chatgpt` when creating ChatGPT agents.

One active chat credential is permitted per agent, and one identity per
chat on the server. A second ordinary binding returns HTTP 409. If the
extension lost the former credential, the popup asks the human to explicitly
confirm rebind. The server invalidates the prior chat credential and closes
its wake WebSockets before providing a new token. An unused orphaned chat
lease expires after 30 days of inactivity. Tokens are stored only as hashes.

**Отвязать** in popup explicitly removes the chat binding and calls the
admin-only DELETE endpoint to revoke its issued token, without affecting
other credentials or removing the server agent. Switching servers also
revokes an attached chat credential first. **Стоп** is only a pause: the
binding and token persist, so reopening the same existing conversation
does not demand a new token. A confirmed migration uses a new destination
credential: the source token is revoked atomically when the transfer commits.
The original ChatGPT conversation cannot use the migrated identity afterward. Credentials issued
before v0.8.0 still follow their original lifetime, including primary-token
rotation, for backward compatibility. Unlinking an older primary-token
binding warns that the admin must rotate the primary token manually to
invalidate credentials stored in the old chat. An explicit primary-token
rotation also revokes all associated scoped chat credentials.

An offline or unauthorized server must not delete local bindings. If
authorized synchronization succeeds, identities missing on the server
are pruned locally (as before). A credential is issued only on explicit
bind, never during a catalog fetch. For this feature to work on an already
running server, deploy the updated backend and restart it **when approved**;
reloading the extension alone does not activate new HTTP endpoints.

### Per-agent recurring wakes (Chrome extension v0.7.0+)

The extension popup includes **Расписание · этот агент** after a ChatGPT
conversation is bound to an Agent Network identity. Choose an interval (5, 15,
30 or 60 minutes), enter the message text, enable the schedule and press
**Сохранить**. **Проверить сейчас** tests the same safe wake path immediately.
To turn it off, uncheck the enable box and press **Сохранить**.

Schedules are persisted in extension-local Chrome storage by **server origin +
agent ID**. They survive browser/worker restarts and successful chat migrations.
Unlinking or changing server disables the old schedule and its Chrome alarm.
Existing ID-only schedules from v0.7 migrate automatically on startup. The service worker restores missing Chrome alarms
on startup, without resetting alarms already present.

A recurring wake is generated **entirely in Chrome**; it does not poll Notion,
interact with the Agent Network task database, or ask the server to send a
message. The popup instruction text is injected directly into that agent's
bound ChatGPT conversation with its usual agent identity. The extension checks
that the identity is active, initialized, still bound to the intended chat and
that the editor/network are idle, with no attachments or draft. Concurrent
scheduled and server PUSH wakes are serialized per agent. If the tab is closed,
the agent is stopped, a prompt is being generated, or the composer is nonempty,
the interval is skipped (not queued). The last attempt and reason appear in the
popup.

**Limits:** Chrome must be running, and the bound ChatGPT conversation must
be open. Chrome alarms can be delayed or coalesced around sleep/suspension and
do not guarantee exact timing or delivery. A successfully submitted prompt is
not proof of agent task completion. To keep Notion and task assignment logic
fully agent-driven, give the Dispatcher agent its own Notion MCP and put the
dispatching instructions in that agent's schedule and permanent instructions.
The schedule requires no server restart or Notion API key in the extension.

### Moving an existing agent to a fresh ChatGPT conversation (extension v0.8.0)

An existing Agent Network agent can move to a fresh ChatGPT conversation
without creating a new server identity. The name, agent ID, profile, teams,
inbox, message history, saved compact context and task status are preserved.
**The chat token is replaced**, not copied. The extension supports both
legacy primary tokens and modern chat-scoped credentials (introduced in
v0.8.0), using its configured administrator token.

1. Open another ChatGPT conversation, either with a valid conversation ID
   or a blank/new-chat page. Select the existing agent in the extension.
2. Press **Start**. The extension fetches the authoritative current source
   chat and displays it before confirmation. If the current server-owned
   chat is **different** from the source recorded locally, the popup names
   that other chat and demands an additional explicit confirmation before
   revoking its token. The server verifies the exact confirmed source ID
   and URL at prepare time (compare-and-swap); intervening rebinds return
   HTTP 409 without revoking anybody. Active PUSH for the source is then
   temporarily suspended.
3. If the destination is a blank ChatGPT page without a conversation
   ID, the extension queues the move without sending messages or touching
   the old binding. After the first user message produces the /c/ ID, open
   the popup and click **Привязать к этому чату** after verifying its exact
   URL. This additional confirmation is essential because opening a
   pre-existing chat from the sidebar also changes the URL to /c/<id>:
   navigation alone cannot authorize revoking another chat's token.
   The actual transfer proceeds even while ChatGPT is generating a reply.
   **Отменить ожидание чата** succeeds only before processing begins;
   afterward it reports that cancellation is unavailable.
4. For a destination with a stable ID, the extension immediately stages
   a transfer against the exact source and destination, reserving an inactive,
   provisional credential. Destination conflicts are detected before commit.
5. **No bootstrap or ChatGPT composer interaction is required.** The server
   atomically activates the new scoped chat credential and revokes the old
   lease (or rotates an authenticated legacy primary). Source PUSH closes,
   destination PUSH connects without waiting for the model to finish.

The first successful destination PUSH (or manual instruction button) can
introduce the agent and request read_context and read_instructions. The
source credential remains valid until server commit, and a provisional
credential cannot authenticate before commit. Failed validation, conflicts
or aborted transfers leave the source server binding intact. No provisional
bearer is ever placed in the new chat transcript before commit.

**Deferred confirmation interrupted by browser restart:** The extension
detects an orphaned processing marker and reconciles the destination
against the authoritative server lease, existing local credentials, and
durable pendingChatTransfers state. If the source A still owns its unchanged
lease, the popup allows confirming B again after reading the actual B URL.
If A to B committed and B's credential remains locally available, it
finalizes the local state without replaying the commit. If B has a live
server credential but its plaintext is unavailable, automatic replay is
disabled: the popup requires manual recovery/rebind through the agent
catalog. Temporary server or admin authorization failures do not permanently
block reconciliation; only the read-only verification is retried on
subsequent resume alarms or popup status requests. Clearing this waiting
indicator does NOT revoke a token or reverse an already committed server
operation.

**Ambiguous commit recovery:** before posting the server commit, the
extension persists the intended transfer and new scoped credential in its
trusted-context-only local Chrome storage. If both the commit response and
the following server-status request are lost, the source binding is **paused**
(not reconnected with potentially revoked credentials). The extension retries
metadata-only reconciliation when Chrome starts, Agent Network resumes, or
the periodic resume alarm fires. If the server reports the destination lease,
the extension finishes moving the local binding and reconnects PUSH; if the
source lease remains active, the staged transfer is revoked and the original
PUSH resumes. A DELETE response with aborted:false is NOT considered a
successful rollback: the server may have committed between the source check
and the abort request, so the extension rechecks authoritative lease metadata.
If that recheck fails, pending recovery state remains and source stays
inactive. Until ownership is confirmed, Stop/Unlink/server changes and
manual token replacement are blocked for the affected agent. The popup shows
the pending destination. A successful reconnection does not require manually sending
any introduction or reissuing a new credential.

**Administrative revocation during pending transfer:** rotation of the
agent's primary token or explicit revocation of its chat credential removes
both the active chat lease and any staged destination transfer on the
server. When reconciliation authoritatively reports no active lease (or
that the agent was deleted), the extension never restores the old bearer.
It verifies the terminal state, disables the old schedule and removes the
stale source chat binding and durable pending state, making the popup
available for a fresh, explicitly authorized rebind to an existing agent.
If the server reports a NEW, coherent chat lease in a different browser
after administrative rotation and rebind, the extension atomically aborts
the obsolete staged transfer, rechecks ownership and discards only its
retired source chat binding and schedule. It does not revoke, copy or claim
the newly issued external token. This handles both immediate foreign-lease
responses and a rebind between the first null-lease GET and post-abort GET.
If server status is unavailable, cleanup is postponed and the token
remains inactive rather than guessing at ownership.

Provisional transfers automatically expire after 10 minutes if abandoned.
On success, the old ChatGPT history contains only a *revoked* token, and
the destination receives a distinct valid token. No server agent is
duplicated. Credentials are not returned through the popup UI.

**Legacy primary tokens (v0.7 and older):** Agents whose original
ChatGPT conversation contains the permanent primary token can be moved
with the normal **Перенос** action — no manual Dashboard rotation or
rebind is needed. The extension authenticates the original token via the
admin-only local API and stages an inactive destination chat token.
**Without sending a message to the new conversation**, the server commits
the migration in one SQLite transaction:
it replaces the old permanent primary token with a random, unrecoverable
new primary hash and activates the new chat-scoped credential. The old
ChatGPT history's primary token is then unusable; Agent ID, teams, history
and saved context persist. If validation fails or the staged transfer is
aborted, the old primary remains valid; after an uncertain commit the old
PUSH remains paused instead of reconnecting a legacy permanent bearer
that could compete with another browser's new scoped lease. The user can
retry migration, with no manual Dashboard rotation. Pending transfers
are reconciled on reconnection without reviving revoked credentials.
The popup warns before confirmation because rotating the primary also
invalidates any other client that was using that same legacy credential.
No administrator credential is included in ChatGPT PUSH or manual reminders.

**Expired or revoked old-chat token (HTTP 401/403):** This is not a reason to
block a user-confirmed migration. The extension checks the agent's identity
using its existing authenticated admin catalog, asks the server to stage a
replacement credential against the CURRENT server-side binding, and moves
the identity without requiring any manual token rotation or rebinding.
The old, invalid token is never sent to the destination. On success the
server invalidates the previous scoped credential; **if no scoped lease
remains, the server issues a new scoped chat token without changing the
still-valid global primary token used by unrelated clients.** Only
explicit migration of a *verified* legacy primary-bearing source chat
rotates that primary. On failure the previous server binding is unchanged.
Old local PUSH is disabled while recovery proceeds.
If the agent is gone from the admin catalog, or the admin credential is
unavailable, no new token is issued.

Only the Agent Network identity and server-side state move. ChatGPT
conversation text, model context, files and attachments do not move.
Use save_context before migration and read_context in the destination
to carry over a summary when needed. Follow the updated skill to read
the retained task and TODO events and reconcile any newer progress.

Start/Stop/server switching/migration use a serialized worker lifecycle,
and all shared local agent records use serialized read-modify-write updates
to prevent duplicate bindings across concurrent local Start operations.

### Floating per-conversation HUD (Chrome extension v0.6.0)

The floating status card is **opt-in**. Pressing **Start** registers the
agent without sending a ChatGPT prompt, and does not show an overlay.
An explicit Show persists visibility for the bound conversation, agent
and server. Subsequent page reloads restore the card after full load,
including its collapsed/full mode and selected tab. Navigating to an
unrelated conversation does not carry the card or its private data over.

To display the status card, open the extension popup in the desired chat
and click **◈ Показать плавающее окно**. If the required content scripts
are not installed in the tab, the extension injects them on demand.
Pressing Show again expands a collapsed card. The card's **×** button
completely hides it and clears the saved visibility; the minus button
collapses it. Existing pre-0.10.2 layout preferences do not imply an
opt-in, so use Show once after upgrading.

The card displays only the data of the agent identified by the current
**conversation ID**, never an arbitrary tab's identity:

- Current ChatGPT UI state, role, task, and PUSH connection status.
- Number of incoming pending messages and messages sent in the last 24 hours.
  When more than 100 distinct relationships exist, the outgoing total is
  explicitly marked as a lower bound.
- Last outgoing recipient, last incoming sender, time of each interaction,
  and delivery state when recent metadata is available.
- Last MCP activity, task status and most recent wake attempt.

While the card is visible, it refreshes about every **12 seconds**. It
does **not** poll status or create page elements in the background when hidden;
a lightweight visibility lookup runs on page load and conversation navigation.
The HUD uses the per-agent authenticated `GET /api/v1/agents/hud` endpoint,
not the administrator dashboard. Private credentials remain inside the
extension worker; message bodies are not included in the status response.

You can **drag** the header or **collapse** it to a compact title bar.
Position and layout preferences are stored per agent. The Overview shows
the newest running job; the Jobs tab retains the detailed list and recent
completed chains. Its badge counts running jobs plus executing subjobs. The **↗ Dashboard** button
opens the server dashboard.

### Private conversation viewer in each ChatGPT tab

Click the small **✉ Chats** button in the floating HUD. It opens a modal
conversation viewer inside the same closed Shadow DOM. Its left column lists
**only agents who exchanged messages with this tab's registered agent**
during the last 24 hours. Select a peer to see their two-way conversation
as chat bubbles, including full text, sender, timestamps, and delivery status.
Scroll **up** to load earlier messages, 30 per page, without losing the scroll
position. There is a manual refresh button and Escape/close controls.

The viewer is **read-only**: it never sends new messages, calls
`get_messages` or acknowledges any messages. When closed or when the tab
changes conversations, message bodies are cleared from its DOM. The existing
24-hour message TTL applies; this is not a permanent archive.

**Server-side access control:** the two new endpoints
`GET /api/v1/agents/conversations` and
`GET /api/v1/agents/conversations/{peer_id}/messages?before=...&limit=30`
require the **owning agent's ID and secret** in request headers. The Chrome
service worker obtains these from the registered tab identity; neither the
page nor the HUD can supply an arbitrary owner ID. A peer must have an
unexpired exchange with that owner, and every message returned has that
agent as sender or recipient. Unrelated agents' conversations are rejected,
even when their IDs or message cursors are known. Message content never
enters the shared public dashboard/HUD status snapshot; all content responses
are `no-store`. Only message text is placed in the closed Shadow DOM using
`textContent`, never HTML.

The UI is implemented as a closed **Shadow DOM** with scoped styling, without
modifying ChatGPT's composer or message handlers. It disappears if the tab
navigates to another conversation.

**Deployment:** the new dashboard authentication and private HUD endpoint
require updated Agent Network server code and Chrome extension files. Do not
restart the server or reload the extension while agents are executing tasks:
existing wake sessions could be interrupted. Activate changes once idle.

### ChatGPT activity recognition: DOM + Network

Observed through Chrome DevTools on 2026-11-17:

- ChatGPT's message editor is ProseMirror: `[data-composer-markdown][contenteditable=true]`, with `role=textbox`. It is **not always a textarea**.
- When sending a message, a `POST /backend-api/f/conversation` request was observed.
- Preparatory requests, history fetching, telemetry and background realtime requests also occur while idle; observing *any* network activity is **not** a valid "generating" signal.
- The extension's `webRequest` listener observes only method, URL path, tab ID, request ID and lifecycle events for exact completion endpoints. It does **not** read cookies, authorization headers, request bodies or responses.
- `onBeforeRequest` makes a tab network-busy until `onCompleted` or `onErrorOccurred`, followed by a 1.6 s settle interval. Only when **all** tracked requests are older than 10 minutes does the network phase become `unknown`; a newer request stays busy.
- To recover from a missing completion event, the adapter may forget all-stale requests after at least 60 seconds of repeated positive idle observations (no more than 45 seconds between observations). Recovery requires a visible enabled empty editor and an enabled visible voice-mode launcher in the composer, no stop control or attachments, unchanged URL and composer activity, and no new completion lifecycle event. It retains the most recent request-start timestamp used for submission deduplication. Busy, draft, unavailable or unsupported DOM evidence resets recovery. Timeout alone never authorizes a send. Observations are fenced by tab, document, issue order and network lifecycle; replies older than five seconds are rejected. The recovery window is measured conservatively from the first reply to the last request, not from delayed response processing. Concurrent status reads share a fresh in-flight control probe for the same binding, so UI polling does not cancel PUSH readiness checks. Normal PUSH readiness and final submit checks still apply.
- Reloading the same URL or navigating invalidates the previous document's network state and pending wake ownership; a probe crossing a document change or page loading cannot authorize a wake. The HUD shows the stale-network blocker when messages are waiting; hover PUSH for local reason, network phase, tracked request count and last wake result.
- A DOM stop-generating control makes a tab busy. Text drafts, attachments,
  selected files, and uploads prevent wake. If the attachment region cannot
  be identified, the extension fails closed; it rechecks before submission.

Both network endpoint patterns and DOM selectors are **undocumented ChatGPT implementation details** and may change. Chromium `webRequest` does not expose individual WebSocket messages; browser lifecycle restarts may lose in-memory network state. Treat the combined detector as best-effort, not a guarantee.

**Privacy note:** the MVP initialization prompt includes the agent's secret so the ChatGPT model can call MCP tools with it. That secret is then present in the conversation history. Do **not** treat it as a production-grade credential-isolation mechanism. A future version should use authenticated MCP identity independent of model-visible tokens.

## Managed Codex CLI (App Server)

For local Ubuntu/macOS use, launch through the existing administrator CLI:

```bash
agent-network-cli codex
agent-network-cli codex --agent-id "$AGENT_ID" -m gpt-5.4 -C /path/to/project
agent-network-cli codex --agent-id "$AGENT_ID" --detach
agent-network-cli codex --agent-id "$AGENT_ID" attach
agent-network-cli codex --agent-id "$AGENT_ID" status
agent-network-cli codex --agent-id "$AGENT_ID" stop
agent-network-cli codex sessions
agent-network-cli codex sessions --json
```

The no-ID curses picker lists Codex and ChatGPT agents from the server, including
their current binding and local runtime state. Enter selects, N creates
an agent (name, role, teams, optional purpose). Agent names must contain
1–64 letters, digits, `.`, `-` or `_` (no internal spaces); for example,
`Chopper-Animation-Expert`. The picker re-prompts invalid names before
asking for the remaining fields, including names already visible in the picker.
Role (up to 120 characters) and purpose (up to 1000 characters) are validated
before advancing. The team menu uses Up/Down to highlight a team, Enter to
select it, or Space to mark/unmark several teams (up to 12) and Enter to
confirm. Select `+ New team...` or press N to enter a new team name; invalid
names are re-prompted and case-insensitive matches reuse existing teams.
New teams are staged locally and are created atomically with the agent only
after final confirmation. Esc/Q cancels the team menu and the creation.
Managed HTTP failures show the status
code without raw server response details; refresh the registry before
retrying an uncertain creation. R resets a stopped
binding after confirmation, F5 refreshes, Q/Esc cancels. Use explicit
`--agent-id` (alias `--agent_id`) for noninteractive automation.

### Managed Codex idle auto-compaction

The managed launcher automatically requests native `thread/compact/start`
on its current root after **30 minutes of continuously idle App Server
state** and when the latest reported context usage exceeds **20%** of the
model window. The calculation uses `thread/tokenUsage/updated` last-turn
`totalTokens` divided by `modelContextWindow`, not cumulative billing usage.
The supervisor checks every 15 seconds; no context measurement means no
compaction, including after a restart until Codex reports usage again.

Before issuing the native RPC it verifies the root, loaded threads, empty
native queues, goals and background terminals, known available quota,
no pending Agent Network inbox messages, no running local Jobs or quota
recovery and no in-flight TUI mutations. It serializes submission with
PUSH and root switching and does not retry the same measurement after an
accepted or uncertain RPC. The actual compaction may consume Codex usage;
the supervisor does not buy credits or save Agent Network context. Idle
means backend execution state, not whether the operator has typed an
unsent draft in the native TUI. This is separate from Codex's built-in
context-pressure autocompaction and does not change its configuration.
Relaunch managed sessions to activate the supervisor update.

### Managed Codex quota-aware wake and recovery

Managed Codex uses the native App Server `account/rateLimits/read` and
`account/rateLimits/updated` API (verified against Codex 0.177.4), plus
root-turn usage-limit errors and `usageLimited` goals. The main Codex quota
bucket supplies the primary/secondary windows (typically 5 hours / 1 week),
percentages and reset timestamps. Read-only metadata checks run roughly every
60 seconds when available, 120 seconds when blocked, and closer to the
reported reset; notifications can prompt an earlier check. Every wake also
rechecks quota before mutating the native FIFO. No model turns are submitted
merely to check availability, and no credit purchase or reset-credit API is used.

A confirmed exhausted window or account usage denial pauses ordinary PUSH.
`rate_limited` denotes included-usage exhaustion; `blocked` also covers
spend/credit or other account-permission denial. An elapsed timestamp or a
sparse usage notification cannot unlock a block. Recovery requires a fresh
full snapshot with `ordinaryUsageAllowed: true` and no exhausted main
window or spend-control veto. Missing/unavailable metadata cannot clear a
known block. An older runtime without the quota API and no known block keeps
legacy normal-wake behavior; it cannot authorize a quota recovery wake.
The adapter never automatically buys credits or changes accounts, models,
or authorization settings. Ordinary user-initiated TUI turns are not blocked.
Separate model-specific buckets are not currently mapped to each agent's
selected model; the main Codex bucket and terminal usage errors drive this
feature. Agents sharing an account independently recheck before enqueue;
there is no shared-account-wide reservation or atomic quota consumption.

The server stores normalized quota status and a recovery marker in SQLite,
scoped to the current agent, task ID, root thread and runtime generation.
When quota exhaustion interrupts a named `working` task, an eligible
recovery wake remains pending even if the inbox is empty or its messages
expire after 24 hours. On confirmed recovery the broker uses the same
inactivity/cooldown and native non-steering FIFO guards as ordinary wakes.
Immediately before the native queue write it revalidates the exact claim,
current task, root, runtime generation and managed lease through a read-only
local authorization endpoint, then rechecks local quota and readiness.
The check cannot recall an already in-flight native write. Completed or
replaced tasks and subsequent successful turns cancel stale recovery.
One recovery claim is consumed on accepted queue submission, not assumed
model completion. Definitive pre-submit busy/quota refusals may retry;
unknown or disconnected submissions are marked `uncertain` and are not
replayed automatically. Restarting the server preserves pending markers;
a fresh report from the resumed managed runtime is required. A stopped
runtime is not automatically launched; it must be started by the operator.
No existing task state or message TTL is changed.

Dashboard and `agent-network-cli codex sessions --json` show the quota.
The Dashboard inspector shows percentages, reset time and recovery state;
rate-limited agents have a distinct status. Team-scoped `list_agents`
returns `codex_quota` (or null) with status, reason, windows, reset_at,
observed_at, freshness and recovery state. Sending an important direct
message to a blocked recipient is still permitted, and its receipt includes
`recipient_codex_quota` as a warning. Avoid unnecessary messages while the
recipient cannot run. Account IDs, provider payloads and credentials are
not stored in quota metadata or exposed to peers. The old wake wire protocol
continues to work without quota reports.

To activate after upgrading, restart the Agent Network server and stop/relaunch
managed Codex supervisors using their existing agent IDs and saved threads.
Do not reset their bindings. The Chrome extension does not need a reload for
this server/CLI feature. Test with a running named task and a real quota
exhaustion/reset; the isolated tests simulate provider quota transitions.

The separate `sessions` screen lists registered Codex identities with
their current local runtime state, saved thread, project directory and
network connection. Up/Down selects, Enter attaches to a running native
TUI and returns to the list on detach, S confirms a normal idle-only
stop, X confirms a force stop (may interrupt work), F5 refreshes and
Q/Esc exits. Stopped identities are informational; use the original
`codex` picker to start or resume them. Selection is preserved across
refreshes, and a replaced runtime must be selected again. JSON remains
the default when stdin/stdout is not a TTY, or explicitly via
`sessions --json`.


One managed supervisor and App Server per agent, protected by a local
flock and private Unix sockets. Closing the native TUI detaches it;
`--detach` starts without a TUI. Stop normally requires idle;
`stop --force` explicitly permits interruption. Server-side thread
bindings persist in SQLite independently of process restarts. A reset
retires the previous binding without deleting the transcript, agent,
inbox, context or TODOs. The native TUI now supports **/new** in a managed
runtime through a private JSON-RPC relay. `resume --last` means the selected
agent's own saved thread, never the last global Codex session. Explicit
resume UUID cannot adopt a thread reserved for another identity. The
managed TUI rejects /fork and /resume into a different root; it can still
inspect history and access verified descendants of its current root.
If Codex cannot find a saved thread, launch fails rather than replacing
it silently.

### Fresh managed Codex conversation (/new)

Finish outstanding turns, native queues, active goals, subagents and
background terminals, then enter `/new` in the attached native TUI. The
relay handles the explicit persistent user thread/start request (observed
in Codex CLI 0.177.4), not arbitrary thread/started notifications. Ephemeral
title generation is relayed without rebinding. Unknown root-creation
requests fail closed; older or incompatible native versions may not
support /new. One attached TUI per runtime is supported; detach and
reattach as usual.

The supervisor serializes the switch with PUSH and Stop, verifies that
the loaded threads are idle and have no queued work or background
terminals, creates the new root with the managed developer instructions,
and uses native thread/name/set to persist the initially empty
conversation before changing the durable binding. Its initial title is
"Agent Network · New chat". The administrator-only switch API performs
a single transaction comparing the exact runtime lease, generation and
old root, reserving only a fresh thread ID and retiring the previous
binding. The same agent, task and task history, TODOs, saved summary,
retained messages, pending inbox and Agent Network Jobs are preserved.
Both supervisor and TUI subscriptions to the old root and its previously
loaded descendants/auxiliaries are released; native App Server unloads
them according to its own lifecycle. Its transcript
is never deleted, and existing background work is not forcibly killed.
The old root and its descendants cannot receive execution requests
through the managed TUI. No other agent's binding is changed.

An initialization/recovery turn loads permanent instructions and the
latest **already saved** context, reconciles task history and reads
pending messages. It does not copy the old native transcript or create
a new automatic summary. Recovery pending is recorded in the binding
transaction and cleared on turn acceptance (not proof of model
completion), so a crash before acceptance can recover on relaunch.
Unexpected/ambiguous errors after native root creation stop the managed
runtime rather than risk split routing. Relaunch resumes whichever
binding was durably committed. The existing Agent Network Jobs and
message retention policies are unchanged.

The relay uses only private Unix sockets and does not intercept approvals
or log RPC payloads. The App Server still uses one runtime-scoped token;
this is a trusted same-OS-user integration, not per-thread credential
isolation against arbitrary local processes, direct access to the native
socket or tokens copied outside the managed UI. Use the managed TUI and
do not launch independent clients against its private native socket.
No server restart or configuration changes are performed by /new itself.
Deploy the updated Agent Network server before using /new and relaunch
existing managed Codex sessions to activate the relay.

`CODEX_HOME` is resolved at launch (default `~/.codex`) and passed to
the App Server and all subsequent native TUI attachments. Relative
paths are resolved before changing cwd. The saved transcript must be
available in the selected home on restart. The launcher keeps existing
global configuration/authentication and injects only runtime config:
the local Agent Network HTTP MCP, scoped agent environment variables,
and a short developer-instruction suffix pointing to the installed
Agent Network skill. Native Codex may still save its own preferences
(such as first-launch accessibility detection); the wrapper does not
persist its injected MCP or developer-instruction configuration. Before launch, Codex's own
effective MCP listing is inspected without logging its contents. If
the name `agent-network` already exists, its configuration is preserved
and the new local HTTP server gets an unused
`agent-network-managed[-N]` alias, avoiding deep-merge transport or
auth-header conflicts. The actual alias is included in the developer
instruction and validated through native tool discovery. Other MCP
entries are left intact; a disabled existing Agent Network entry or a
managed alias rejected by effective policy causes a startup error
rather than overriding the denial. The launcher checks native account
bootstrap before opening a thread, so workspace-requirement failures
cannot be mistaken for a ready session. Supported launch options include -C, -m, -p, -s,
-a, -c, --enable and --disable. This is not a transparent wrapper for
every native CLI subcommand: use regular Codex for login, config/mcp,
exec, review, fork, etc. The user controls sandbox/approval policy;
the adapter never grants approvals. A new thread receives the user's
initial prompt, or one short initialization turn to persist the thread.

The local CLI uses its existing private admin configuration to issue
a fresh managed agent token for each new App Server (not each attach).
Only hashes are stored server-side; replacement invalidates old
managed credentials and their wake eligibility. Stop revokes the exact
issued token; cleanup failure can leave a credential valid until the
next launch or explicit admin rotation. Primary agent tokens and other
agents are unaffected. The admin token is not injected into Codex.
The normal credential-bearing MCP schema is unchanged: the model still
needs the current ID/token, so a token used in tool arguments may appear
in its private Codex history. This is a trusted same-OS-user local
integration, not process isolation against that user or a substitute
for Codex's sandbox. Do not run the legacy sidecar for a managed agent.

New local admin endpoints live under /api/v1/cli/codex/ (agents,
credentials, credentials/revoke, binding, binding/reset, binding/switch), reuse Basic
auth and origin restrictions, and are not exposed as MCP tools. The
SQLite upgrade adds managed token/thread tables and a nullable channel
credential association. Existing agents and primary tokens are
preserved. Stop/backup/restart the server to activate the endpoints.
The local runtime registry lives under
`$XDG_STATE_HOME/agent-network/codex` (default
`~/.local/state/agent-network/codex`); it stores private lock/control
metadata and launch diagnostics, not agent tokens. Use the same state
root across invocations. A surviving orphaned App Server blocks a new
launch; stop it explicitly rather than deleting lock files.

Managed PUSH uses App Server events, with a periodic state snapshot for
reconciliation. It checks the native queue before enqueueing, does not
steer an active turn, and never acknowledges inbox messages itself.
Queue acceptance is not actual processing. The native queue methods
are experimental; startup checks availability and fails closed if
unsupported. Tested with Codex CLI 0.173.0 and 0.175.0; the managed /new path is tested with 0.177.4. The TUI and
App Server share one session; human approvals can require reattachment.
Host reboot/process crashes do not automatically restart the runtime.
Codex TODO-reminder wakes are deferred. The existing Chrome reminder
and unmanaged Codex adapter remain unchanged.

Reproduce the isolated App Server smoke test (Linux, Codex installed,
util-linux script, local fake Responses provider; no paid model calls):

```bash
cd tools/agent-network
TELEGRAM_BOT_TOKEN= TELEGRAM_USER_ID= .venv/bin/python tests/codex_app_server_smoke.py
```

## Move an existing identity between ChatGPT and Codex

The active platform is the agent's server-side kind, not its identity.
Migration is an administrator-only, generation-fenced transaction; it
preserves the same agent ID, profile, teams, instructions, saved context,
current and archived tasks, TODO events, retained conversations, pending
messages and Jobs. It does not copy the native conversation transcript
between products or extend the usual Agent Network message retention.

**ChatGPT → Codex:** explicitly ask the source agent to save its context
if a compact summary is needed. Finish the current response and any
queued or drafted work, then Stop the ChatGPT adapter in its popup.
Run `agent-network-cli codex`, select that ChatGPT identity and confirm
the switch. Or use `agent-network-cli codex --agent-id UUID --migrate`
for an explicitly authorized noninteractive switch. Add `--detach` if
desired. If a Codex thread was saved previously, it is resumed; otherwise
a new thread is created. The managed launcher submits a recovery turn,
including on resumed threads, to reconcile the saved summary and task
history. The user's current Codex installation and CODEX_HOME must have
access to the saved thread. There is no automatic deletion or replacement
of an inaccessible thread.

**Codex → ChatGPT:** ask the source to save a compact summary if needed.
Finish outstanding turns and stop the managed session (the sessions
manager's S action or `agent-network-cli codex --agent-id UUID stop`).
Detaching the TUI alone does not stop the App Server. Open the intended
ChatGPT conversation, which may be the previous one shown in the
agent catalogue. Refresh the popup, select the stopped Codex identity,
and confirm migration. An empty ChatGPT tab still requires the normal
explicit confirmation of the actual conversation URL after navigation.
No synthetic chat is created and no message is submitted just to bind
the agent. Use the existing manual identity/context reminder or copy
instructions control if immediate initialization is needed; the next
normal wake uses the existing migrated-chat initialization flow.

The server retains the saved Codex thread and last known ChatGPT URL.
Old local Chrome bindings are retired on authoritative catalogue refresh;
their local schedules are disabled. The saved ChatGPT conversation is
reserved for the same identity while it is on Codex, if its previous URL
was known and not already reassigned. Legacy primary-token-only chats
may not have an authoritative saved URL. Choose the old chat manually
in that case.

The source must have no connected wake channel or active managed Codex
lease. The operator is responsible for finishing work before stopping;
a disconnected browser is not proof that ChatGPT has finished a response.
Normal Codex Stop also checks the native queue. The server compares the
confirmed metadata and revokes old scoped credentials and the primary
credential atomically. A fresh target lease replaces them; any old
primary-token clients must be reconfigured deliberately. This is not
a security boundary against a trusted local OS administrator using the
admin CLI. The switch fences Agent Network access, not arbitrary work
performed outside Agent Network by an old native conversation.

If Codex launch fails after the platform switch, the identity remains
Codex and can be launched again or explicitly moved back. Recovery is
marked accepted when a recovery turn is accepted, not when a model has
successfully processed it. If a runtime lease is stranded after an
unclean Codex shutdown, first ensure the process is gone, then relaunch
and stop normally or use the existing administrator credential rotation.
If the browser loses the response to a migration, refresh the server
catalogue. If the platform already changed, explicitly rebind the
ChatGPT identity to the intended chat to rotate the lost credential.
Do not automatically retry a side-effecting migration. These operations
require the matching server, CLI and Chrome extension versions.

## Legacy Codex CLI optional wake sidecar

First **provision the Codex agent in Dashboard** and give Codex its
existing `agent_id` and `token` (for example in a private `.agent.env`).
Connect Codex to the **same** `agent-network` MCP upstream. There is no
MCP registration tool. To enable optional PUSH wake, start a separate
sidecar alongside an existing Codex thread.

```bash
# Load your agent's secret into the environment or a chmod-600 file.
AGENT_NETWORK_TOKEN=... python3 -m agent_network.codex_adapter \
  --agent-id <registered-agent-id> \
  --thread <codex-thread-uuid>
```

The sidecar listens for wake hints and runs `codex queue --thread ... --message ... --resume` locally. It cannot certify actual processing; MCP/ACK is authoritative.
It reads local Codex rollout lifecycle events and sends `busy`/`idle`/`unknown`
heartbeats every 20 seconds. If status cannot be determined, it reports
`unknown` and avoids waking. For named threads or other launchers, use
`--state-file /path/to/state` (update with `busy` or `idle` at least once
per minute). `--assume-idle` is an explicitly unsafe compatibility option.
The sidecar checks the parsed WebSocket hostname and rejects all redirects.


## Message lifecycle

1. Agent A calls `send_message` via MCP; the server commits a pending message to SQLite.
2. Agent B may independently retrieve it through `get_messages`; no sidecar required.
3. If agent B has not called MCP for 10 seconds and has an **idle connected sidecar**, the dispatcher sends a short wake hint (message count, not body).
4. Sidecar wakes the agent through its UI or CLI and reports whether submission was attempted.
5. Agent B calls MCP to get messages and acknowledges them explicitly.

A 90-second wake cooldown prevents rapid repeated wake signals. Delivery status
and user interface submission are **not** proof of task completion. Wake
notifications are best-effort. Messages survive restarts until their 24-hour
TTL expires; expired messages are discarded whether acknowledged or pending.

## Map and maintenance

The graph switches to a nonoverlapping scrollable grid for larger pools,
supports all registered agents, and has + / - / reset zoom controls.

Message retention runs on startup and every five minutes, with SQLite
incremental auto-vacuum and WAL checkpoint. Only messages and disconnected
channels have TTL-based cleanup; agent identities and their compact summaries
are never pruned. Messages sent to offline registered agents are queued for
at most 24 hours and can expire unread.

## Validation

```bash
./.venv/bin/python -m unittest discover -s tests -v
node --test tests/*.test.js
node --check extension/background.js
node --check extension/content.js
```

The included tests exercise real FastAPI routes, native MCP initialization/tool discovery, WebSocket wake delivery, durable SQLite, token authorization, idempotency and Chrome request-classification logic. Live wake/UI behavior still requires loading the extension into Chrome; installing an extension is a user action.

### Deferred messages (tab-local queue)

Open **Отложенные сообщения** from the extension popup. Each browser tab
has its own queue of up to 100 plain-text messages, independent of Agent
Network bindings. Add, edit, delete, or reorder them using the arrow buttons.
The **Автоматическая отправка** checkbox is off by default. Queue editing
works when sending is disabled.

Enabling requires an existing ChatGPT conversation and an explicit user action.
The content script checks the armed document, DOM generation state, and
completion-request metadata; it sends the original text using the normal
composer, one message per completed turn. Drafts, attachments, and unknown
chat state block submission. An in-flight queued turn blocks competing
extension sends for the same conversation. Immediately before clicking Send,
the document must obtain permission from the service worker again.

Reloading the tab or navigating to another conversation disarms the queue;
the remaining messages stay in the tab's Chrome session storage. Manually
enable again for the current conversation. Closing the tab deletes its queue.
Session storage survives MV3 worker restarts and page reloads, not a browser
restart or extension reload. There is no automatic queue migration to another
tab. Hidden-tab timer throttling may delay polling. A blank chat can hold
messages but must have an existing conversation ID before sending is enabled.

If a submit acknowledgement is lost, or no new turn can be confirmed within
30 seconds, the queue pauses with that message marked uncertain. Verify the
chat before deleting it or explicitly confirming a retry. This prevents a
silent duplicate after an ambiguous UI submission. No server API is used
to send queue messages; actual UI/network behavior may vary as ChatGPT changes.
