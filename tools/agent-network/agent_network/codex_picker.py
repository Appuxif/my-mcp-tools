"""Interactive administrator-only selector for managed Codex identities."""
from __future__ import annotations

import curses
import http.client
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
    kind = record.get("kind", "codex")
    return f"{clean(record['name'])}  |  {clean(kind)}  |  {clean(record['role'])}  |  {clean(state)}  |  {thread}"


def session_line(record, live):
    state = ("starting/stopping" if not live.get("ready") else live.get("state", "unknown")) if live else (
        "connected elsewhere" if record.get("connected") else "stopped")
    return f"{clean(record['name'])}  |  {clean(record['role'])}  |  {clean(state)}"


def session_rows(root, port=None, *, include_chatgpt=False):
    rows = []
    records = codex_agents(port, include_chatgpt=True) if include_chatgpt else codex_agents(port)
    for record in records:
        aid = identifier(record["agent_id"])
        record = {**record, "binding": checked_binding(record.get("binding"))}
        rows.append((record, control(root, aid, "status")))
    return rows


def pick_screen(screen, rows, *, sessions=False, selected_id=None, notice=""):
    index = next((i for i, (record, _) in enumerate(rows)
                  if record["agent_id"] == selected_id), 0)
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

        put(0, "Agent Network / Codex sessions" if sessions else "Agent Network / Codex",
            curses.A_BOLD)
        if sessions:
            running = sum(bool(live) for _, live in rows)
            put(1, f"{running} running / {len(rows)} identities  |  {notice}" if notice
                else f"{running} running / {len(rows)} identities")
        else:
            put(1, "Select Codex or migrate a stopped ChatGPT identity")
        page = max(1, height - (9 if sessions else 6))
        top = max(0, min(top, index))
        if index >= top + page:
            top = index - page + 1
        for offset, (record, live) in enumerate(rows[top:top + page]):
            selected = offset + top == index
            text = session_line(record, live) if sessions else line(record, live)
            put(3 + offset, ("> " if selected else "  ") + text,
                curses.A_REVERSE if selected else 0)
        if not rows:
            put(3, "No Codex sessions. Run agent-network-cli codex to create one." if sessions
                else "No Codex agents. Press N to create one.")
        if sessions:
            if rows:
                record, live = rows[index]
                binding = record.get("binding") or {}
                thread = (live or {}).get("thread_id") or binding.get("thread_id") or "-"
                cwd = (live or {}).get("cwd") or binding.get("cwd") or "-"
                put(height - 5, "Thread: " + str(thread), curses.A_DIM)
                put(height - 4, "Directory: " + str(cwd), curses.A_DIM)
                put(height - 3, "Network: " + str((live or {}).get("network", "disconnected")), curses.A_DIM)
            put(height - 2, "Enter: attach   S: stop   X: force stop")
        else:
            put(height - 2, "Enter: open   N: new agent   R: reset thread")
        put(height - 1, "Up/Down: select   F5: refresh   Q/Esc: cancel")
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 27):
            return "cancel", None
        if key == curses.KEY_F5:
            return "refresh", rows[index] if sessions and rows else None
        if not sessions and key in (ord("n"), ord("N")):
            return "new", None
        if rows:
            if key in (curses.KEY_UP, ord("k")):
                index = max(0, index - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                index = min(len(rows) - 1, index + 1)
            elif key in (10, 13, curses.KEY_ENTER):
                return "open", rows[index]
            elif sessions and key in (ord("s"), ord("S")):
                return "stop", rows[index]
            elif sessions and key in (ord("x"), ord("X")):
                return "force_stop", rows[index]
            elif not sessions and key in (ord("r"), ord("R")):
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


def choose_agent(root, port=None, *, include_chatgpt=True):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ManagedError("Use --agent-id when no interactive terminal is available")
    while True:
        rows = session_rows(root, port, include_chatgpt=include_chatgpt)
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
            if record.get("kind") == "chatgpt":
                if live or record.get("runtime", {}).get("connected"):
                    print("Stop the source ChatGPT agent and finish its current turn first.")
                    input("Press Enter to return to the list.")
                    continue
            return record["agent_id"]
        if action == "reset":
            if record.get("kind") == "chatgpt":
                print("Migrate this agent to Codex before resetting its saved thread.")
                input("Press Enter to return to the list.")
                continue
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


def confirm_stop(screen, name, *, force):
    screen.erase()
    height, width = screen.getmaxyx()
    lines = [f"{'Force stop' if force else 'Stop'} {clean(name)}?",
             "This may interrupt an active turn." if force else "Only an idle session can be stopped.",
             "Thread and history are preserved. Confirm [y/N]"]
    for i, text in enumerate(lines):
        if i < height and width > 1:
            try:
                screen.addnstr(i, 0, text, width - 1)
            except curses.error:
                pass
    screen.refresh()
    return screen.getch() in (ord("y"), ord("Y"))


def manage_sessions(root, port, *, attach_session, stop_session):
    """Run the local session manager, returning to the list after attach/stop."""
    selected_id = None
    notice = ""
    while True:
        rows = session_rows(root, port)
        action, item = curses.wrapper(pick_screen, rows, sessions=True,
                                       selected_id=selected_id, notice=notice)
        if action == "cancel":
            return 0
        if item:
            record, snapshot = item
            selected_id = record["agent_id"]
        if action == "refresh":
            notice = ""
            continue
        if not snapshot:
            notice = "No local running session. Use codex to launch it."
            continue
        try:
            if action in ("stop", "force_stop"):
                force = action == "force_stop"
                if not curses.wrapper(confirm_stop, record["name"], force=force):
                    notice = "Stop cancelled."
                    continue
                stop_session(root, selected_id, force=force, expected_nonce=snapshot["nonce"])
                notice = f"{record['name']} stopped."
            elif action == "open":
                # Recheck after selection: never attach a replacement runtime.
                live = control(root, selected_id, "status")
                if not live or live["nonce"] != snapshot["nonce"]:
                    raise ManagedError("Session changed; refresh and select again")
                code = attach_session(live)
                notice = "Detached." if code == 0 else f"Codex exited with code {code}."
        except ManagedError as exc:
            notice = str(exc)
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            notice = "Session request failed. Refresh before retrying."
