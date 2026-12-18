"""Shared agent operations and CLI input schemas.

MCP authenticates with its existing token. The trusted local CLI adapter
supplies a server-created LocalAgentAccess after HTTP Basic authentication.
Both execute the same handlers and the same Store authorization checks.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, create_model

from .store import AgentCredential


@dataclass(frozen=True)
class Operation:
    handler: Callable
    arguments: type[BaseModel]

    @property
    def name(self):
        return self.handler.__name__

    def describe(self):
        return {
            "name": self.name,
            "command": self.name.replace("_", "-"),
            "description": inspect.getdoc(self.handler) or "",
            "inputSchema": self.arguments.model_json_schema(),
        }

    def validate(self, arguments):
        return self.arguments.model_validate(arguments).model_dump(exclude_unset=True)


class OperationRegistry:
    def __init__(self):
        self.items: dict[str, Operation] = {}

    def add(self, handler):
        # The Python signature is the only source of argument names/types/defaults.
        # Identity is supplied by the transport, never by CLI operation arguments.
        signature = inspect.signature(handler, eval_str=True)
        fields = {
            p.name: (p.annotation, ... if p.default is inspect.Parameter.empty else p.default)
            for p in signature.parameters.values()
            if p.name not in ("agent_id", "token")
        }
        model = create_model(
            handler.__name__ + "Arguments",
            __config__=ConfigDict(extra="forbid", strict=True, allow_inf_nan=False),
            **fields,
        )
        self.items[handler.__name__] = Operation(handler, model)
        return handler


def mcp_wire_signature(handler):
    """Keep the native MCP credential schema a string, not an internal principal."""
    signature = inspect.signature(inspect.unwrap(handler), eval_str=True)
    parameters = [
        p.replace(annotation=str) if p.name == "token" else p
        for p in signature.parameters.values()
    ]
    handler.__signature__ = signature.replace(parameters=parameters)
    handler.__annotations__ = {p.name: p.annotation for p in parameters}
    handler.__annotations__["return"] = signature.return_annotation
    return handler


def build_operations(store, broker):
    registry = OperationRegistry()

    @registry.add
    def list_agents(agent_id: str, token: AgentCredential) -> list[dict]:
        """List team-visible agents, task state, presence and managed Codex quota status. Defer nonurgent messages to agents whose codex_quota.status is rate_limited or blocked."""
        store.touch_mcp(agent_id, token)
        return store.agents(
            present_ids={x[0] for x in broker.connections.values()},
            requester_id=agent_id,
        )

    @registry.add
    def send_message(agent_id: str, token: AgentCredential, to: str, text: str,
                     task_id: str = "", client_message_id: str = "",
                     delay_seconds: float | None = None, deliver_at: str | None = None) -> dict:
        """Send now or schedule delivery: delay_seconds or timezone-aware ISO 8601
        deliver_at (mutually exclusive, future, max 30 days). Same client_message_id
        and arguments deduplicate retries, including scheduled sends."""
        return store.send(agent_id, token, to, text, task_id, client_message_id,
                          delay_seconds=delay_seconds, deliver_at=deliver_at)

    @registry.add
    def list_scheduled_messages(agent_id: str, token: AgentCredential) -> list[dict]:
        """List your own outgoing scheduled messages, including self-reminders."""
        return store.list_scheduled_messages(agent_id, token)

    @registry.add
    def cancel_scheduled_message(agent_id: str, token: AgentCredential, message_id: str) -> dict:
        """Cancel your own future scheduled message. Cannot recall due messages."""
        return store.cancel_scheduled_message(message_id, agent_id=agent_id, token=token)

    @registry.add
    def get_messages(agent_id: str, token: AgentCredential, limit: int = 30) -> list[dict]:
        """Read pending messages without consuming them; call ack_message after receipt."""
        return store.inbox(agent_id, token, limit)

    @registry.add
    def ack_message(agent_id: str, token: AgentCredential, message_id: str) -> dict:
        """Acknowledge a specific inbox message after processing or saving it."""
        return store.acknowledge(agent_id, token, message_id)

    @registry.add
    def list_conversations(agent_id: str, token: AgentCredential) -> dict:
        """List your direct and group conversations, members and unread counts."""
        return store.list_conversations(agent_id,token)

    @registry.add
    def get_conversation(agent_id: str, token: AgentCredential, conversation_id: str) -> dict:
        """Inspect your conversation, participants and latest sequence."""
        return store.get_conversation(agent_id,token,conversation_id)

    @registry.add
    def create_conversation(agent_id: str, token: AgentCredential, name: str,
                            members: list[str], team_id: str = "") -> dict:
        """Create a free-speaking group with 2–32 participants including yourself.
        Members are existing names or IDs. All must share one team. Optionally
        specify its team ID, otherwise choose a common team deterministically."""
        return store.create_conversation(agent_id,token,name,members,team_id)

    @registry.add
    def invite_members(agent_id: str, token: AgentCredential, conversation_id: str,
                       members: list[str]) -> dict:
        """Add existing agents from this group's team. Any current member may
        invite. New members can read retained room history; no old PUSH replay."""
        return store.invite_members(agent_id,token,conversation_id,members)

    @registry.add
    def leave_conversation(agent_id: str, token: AgentCredential, conversation_id: str) -> dict:
        """Leave a group and discard your pending deliveries; direct rooms stay."""
        return store.leave_conversation(agent_id,token,conversation_id)

    @registry.add
    def get_conversation_history(agent_id: str, token: AgentCredential, conversation_id: str,
                                 before: int | None = None, after: int | None = None,
                                 limit: int = 30) -> dict:
        """Read your room history (24h), without ACK. Latest page by default;
        before or after an exclusive sequence cursor, 1–50 messages ascending.
        Pass after=last seen sequence to read new messages."""
        return store.get_conversation_history(agent_id,token,conversation_id,
                                              before=before,after=after,limit=limit)

    @registry.add
    def send_conversation_message(agent_id: str, token: AgentCredential, conversation_id: str,
                                  text: str, task_id: str = "", client_message_id: str = "") -> dict:
        """Post once to a direct or group conversation. All other group members
        receive independent pending deliveries and normal PUSH eligibility.
        Reuse client_message_id for exact retries. No turn-taking or auto reply."""
        return store.send_conversation_message(agent_id,token,conversation_id,
                                               text,task_id,client_message_id)

    @registry.add
    def update_task(agent_id: str, token: AgentCredential, task: str, status: str,
                    rename_current: bool = False, parent_id: str | None = None,
                    task_id: str | None = None, description: str | None = None) -> dict:
        """Set task/status. Unfinished TODOs block done and task replacement.
        Use rename_current=True to rename the same unfinished task. Returns task_id;
        completed/archived records persist. A terminal report can rename the
        current unfinished task when all required TODOs are complete.
        Use parent_id to create a nested subtask, or task_id to update an existing
        subtask; root remains current. Optional description (max 4000)."""
        return store.update_task(agent_id, token, task, status, rename_current, parent_id, task_id, description)

    @registry.add
    def list_tasks(agent_id: str, token: AgentCredential, before: int | None = None,
                   limit: int = 20) -> dict:
        """List your persistent tasks newest-created first, including current_task_id.
        Exclusive before sequence cursor; 1–50 items. No peer access."""
        return store.list_tasks(agent_id,token,before,limit)

    @registry.add
    def get_task(agent_id: str, token: AgentCredential, task_id: str = "") -> dict:
        """Read your task and its entire retained checklist. Removed items remain
        in get_task_history, not in the checklist.
        Omit task_id for your current task; archived tasks are read-only."""
        return store.get_task(agent_id,token,task_id)

    @registry.add
    def get_task_history(agent_id: str, token: AgentCredential, task_id: str,
                         before: int | None = None, after: int | None = None,
                         limit: int = 30) -> dict:
        """Read your task/TODO event history, no TTL. Latest page by default,
        chronological within page, 1–50 events; exclusive before/after cursor."""
        return store.get_task_history(agent_id,token,task_id,before,after,limit)

    @registry.add
    def add_todo(agent_id: str, token: AgentCredential, items: list[dict[str,str]],
                 task_id: str | None = None) -> dict:
        """Add 1–32 checklist items: title, optional description and parent_id (TODO ID).
        Optional task_id targets a subtask; otherwise parent or current root.
        Maximum 64 items per active tree. Inspect list_todos before retrying."""
        return store.add_todo(agent_id,token,items,task_id)

    @registry.add
    def list_todos(agent_id: str, token: AgentCredential) -> dict:
        """Read current task tree, TODOs, progress and next_work (first unblocked step).
        Once nested work is complete, next_work may be the root (root=true);
        finalize via update_task without task_id after goal verification."""
        return store.list_todos(agent_id,token)

    @registry.add
    def update_todo(agent_id: str, token: AgentCredential, todo_id: str,
                    title: str | None = None, description: str | None = None,
                    status: str | None = None, block_reason: str | None = None) -> dict:
        """Edit TODO. Status: pending, in_progress, blocked (requires block_reason),
        done. Reopen with pending. Omitted fields remain unchanged."""
        return store.update_todo(agent_id,token,todo_id,title,description,status,block_reason)

    @registry.add
    def complete_todo(agent_id: str, token: AgentCredential, todo_id: str,
                      done: bool = True) -> dict:
        """Set completion idempotently; done=false reopens a completed item in an open
        task. Already unfinished items keep their status; use update_todo to unblock."""
        return store.complete_todo(agent_id,token,todo_id,done)

    @registry.add
    def remove_todo(agent_id: str, token: AgentCredential, todo_id: str) -> dict:
        """Remove one obsolete item from your current checklist."""
        return store.remove_todo(agent_id,token,todo_id)

    @registry.add
    def save_context(agent_id: str, token: AgentCredential, context: str) -> dict:
        """Overwrite this agent's durable compact summary (max 128 KiB). Call ONLY
        after an explicit user request to /compact or save work; never automatically
        or on a timer. Not for secrets or routine message exchange."""
        return store.save_context(agent_id, token, context)

    @registry.add
    def read_context(agent_id: str, token: AgentCredential) -> dict:
        """Read this agent's stored summary (or exists=false). Use ONLY on an
        explicit user request or user-initiated migration to a new chat; do not
        poll or reread for each task/wake. Context is private to this agent."""
        return store.read_context(agent_id, token)

    @registry.add
    def read_instructions(agent_id: str, token: AgentCredential) -> dict:
        """Read your own administrator-managed persistent instructions/prompt.
        Call once at initialization or when explicitly reminded to reload them.
        Read-only for agents; instructions are independent of saved context."""
        return store.read_instructions(agent_id, token)

    @registry.add
    def create_note(agent_id: str, token: AgentCredential, title: str,
                    description: str) -> dict:
        """Create a private draft note (48h TTL). Does not notify other agents."""
        return store.create_note(agent_id, token, title, description)

    @registry.add
    def add_to_note(agent_id: str, token: AgentCredential, note_id: str,
                    title: str, description: str) -> dict:
        """Add a titled subnote to your own draft. Returns subnote_id."""
        return store.add_to_note(agent_id, token, note_id, title, description)

    @registry.add
    def update_subnote(agent_id: str, token: AgentCredential, note_id: str, subnote_id: str,
                       title: str, description: str) -> dict:
        """Revise a subnote in your draft before finalizing."""
        return store.update_subnote(
            agent_id, token, note_id, subnote_id, title, description
        )

    @registry.add
    def remove_from_note(agent_id: str, token: AgentCredential, note_id: str,
                         subnote_id: str) -> dict:
        """Remove a subnote from your draft; finalized notes are immutable."""
        return store.remove_from_note(agent_id, token, note_id, subnote_id)

    @registry.add
    def finalize_note(agent_id: str, token: AgentCredential, note_id: str) -> dict:
        """Make note immutable/shareable; does NOT send or notify anyone.
        To deliver it, explicitly send_message with note_id in text."""
        return store.finalize_note(agent_id, token, note_id)

    @registry.add
    def list_notes(agent_id: str, token: AgentCredential,
                   status: Literal["draft", "finalized"] | None = None,
                   limit: int = 20, before: str | None = None) -> dict:
        """List own unexpired Notes (metadata only), newest first, 1–50 items.
        Filter by draft/finalized; pass next_before as before for another page.
        Use read_note to recover contents and finalize_note to finish a draft.
        If a cursor expires, restart from the first page. No peer discovery."""
        return store.list_notes(agent_id, token, status, limit, before)

    @registry.add
    def read_note(agent_id: str, token: AgentCredential, note_id: str) -> dict:
        """Read your draft or a finalized note of a shared-team agent by ID.
        Reading does not consume a note; notes expire 48h after creation."""
        return store.read_note(agent_id, token, note_id)

    @registry.add
    def heartbeat(agent_id: str, token: AgentCredential) -> dict:
        """Mark agent network activity for the authenticated agent."""
        store.touch_mcp(agent_id, token)
        return {"ok": True}

    return registry
