"""Interactive administrator-only selector for managed Codex identities."""
from __future__ import annotations

import curses
import sys
import unicodedata

from .codex_runtime import (
    ManagedError, admin_request, codex_agents, checked_binding,
    control, identifier, reset_stopped_binding,
)


def clean(text):
    # Registry data can contain Unicode and terminal control characters.
    return "".join(c if c.isprintable() and unicodedata.category(c) != "Cf" else " "
                   for c in str(text))


def line(record, live):
    binding = record.get("binding")
    state = (live or {}).get("state") or ("connected" if record.get("connected") else "stopped")
    thread = binding["thread_id"][:8] if binding else "new thread"
    return f"{clean(record['name'])}  |  {clean(record['role'])}  |  {clean(state)}  |  {thread}"


def pick_screen(screen, rows):
    index = 0
    top = 0
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    screen.keypad(True)
    while True:
        screen.erase()
        height, width = screen.getmaxyx()

        def put(y, text, attrs=0):
            if 0 <= y < height and width > 1:
                try:
                    screen.addnstr(y, 0, clean(text), width - 1, attrs)
                except curses.error:
                    pass

        put(0, "Agent Network / Codex", curses.A_BOLD)
        put(1, "Select an existing identity or create a new agent")
        page = max(1, height - 6)
        top = max(0, min(top, index))
        if index >= top + page:
            top = index - page + 1
        for offset, (record, live) in enumerate(rows[top:top + page]):
            selected = offset + top == index
            put(3 + offset, ("> " if selected else "  ") + line(record, live),
                curses.A_REVERSE if selected else 0)
        if not rows:
            put(3, "No Codex agents. Press N to create one.")
        put(height - 2, "Enter: open   N: new agent   R: reset thread")
        put(height - 1, "Up/Down: select   F5: refresh   Q/Esc: cancel")
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 27):
            return "cancel", None
        if key == curses.KEY_F5:
            return "refresh", None
        if key in (ord("n"), ord("N")):
            return "new", None
        if rows:
            if key in (curses.KEY_UP, ord("k")):
                index = max(0, index - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                index = min(len(rows) - 1, index + 1)
            elif key in (10, 13, curses.KEY_ENTER):
                return "open", rows[index]
            elif key in (ord("r"), ord("R")):
                return "reset", rows[index]


def create_agent(port):
    teams = admin_request("/api/v1/dashboard/teams", port=port)["items"]
    print("Create a Codex agent (blank name cancels).")
    name = input("Name: ").strip()
    if not name:
        return None
    role = input("Role [Developer]: ").strip() or "Developer"
    print("Teams: " + ", ".join(clean(t["name"]) for t in teams))
    team_default = teams[0]["name"] if len(teams) == 1 else "default"
    selected = input(f"Team names, comma separated [{clean(team_default)}]: ").strip()
    names = [t.strip() for t in selected.split(",") if t.strip()] if selected else [team_default]
    purpose = input("Purpose (optional): ").strip()
    if input(f"Create {clean(name)}? [y/N]: ").strip().lower() != "y":
        return None
    created = admin_request("/api/v1/dashboard/agents", {
        "name": name, "role": role, "kind": "codex", "teams": names,
        "purpose": purpose,
    }, port=port)
    # The primary token in the one-time response is deliberately discarded.
    return identifier(created["agent"]["agent_id"])


def choose_agent(root, port=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ManagedError("Use --agent-id when no interactive terminal is available")
    while True:
        rows = []
        for record in codex_agents(port):
            aid = identifier(record["agent_id"])
            record = {**record, "binding": checked_binding(record.get("binding"))}
            rows.append((record, control(root, aid, "status")))
        action, item = curses.wrapper(pick_screen, rows)
        if action == "cancel":
            return None
        if action == "refresh":
            continue
        if action == "new":
            created = create_agent(port)
            if created:
                return created
            continue
        record, live = item
        if action == "open":
            return record["agent_id"]
        if action == "reset":
            binding = record.get("binding")
            if live or record.get("connected"):
                print("Stop this agent before resetting its thread.")
            elif not binding:
                print("This agent has no saved thread.")
            elif input(f"Unbind {clean(record['name'])}'s saved thread? "
                       "The previous conversation remains on disk. [y/N]: ").strip().lower() == "y":
                if reset_stopped_binding(root, record["agent_id"], binding["thread_id"], port):
                    print("Thread reset. Select the agent to start a new session.")
                else:
                    print("Binding changed; refresh and try again.")
            else:
                continue
            input("Press Enter to return to the list.")
