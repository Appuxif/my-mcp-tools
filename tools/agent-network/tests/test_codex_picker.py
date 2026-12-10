import curses
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import uuid

from agent_network import codex_picker as picker


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.aid=str(uuid.uuid4())
        self.tid=str(uuid.uuid4())
        self.record={"agent_id":self.aid,"name":"Developer","role":"Engineer",
                     "binding":{"thread_id":self.tid,"cwd":"/tmp"},"connected":False}

    def test_key_navigation(self):
        screen=Mock()
        screen.getmaxyx.return_value=(24,90)
        other={**self.record,"name":"Reviewer"}
        screen.getch.side_effect=[curses.KEY_DOWN,10]
        self.assertEqual(picker.pick_screen(screen,[(self.record,None),(other,None)]),
                         ("open",(other,None)))
        for key,action in [(ord("n"),"new"),(ord("q"),"cancel"),(curses.KEY_F5,"refresh")]:
            screen.getch.side_effect=[key]
            self.assertEqual(picker.pick_screen(screen,[]),(action,None))
        screen.getch.side_effect=[ord("r")]
        self.assertEqual(picker.pick_screen(screen,[(self.record,None)]),("reset",(self.record,None)))

    def test_reset_confirm_then_open(self):
        reset_record={**self.record,"binding":None}
        with patch.object(picker.sys.stdin,"isatty",return_value=True), \
             patch.object(picker.sys.stdout,"isatty",return_value=True), \
             patch.object(picker,"codex_agents",side_effect=[[self.record],[reset_record]]), \
             patch.object(picker,"control",return_value=None), \
             patch.object(picker.curses,"wrapper",side_effect=[("reset",(self.record,None)),("open",(reset_record,None))]), \
             patch.object(picker,"reset_stopped_binding",return_value=True) as reset, \
             patch("builtins.input",side_effect=["y",""]):
            self.assertEqual(picker.choose_agent(Path("/tmp"),8787),self.aid)
            reset.assert_called_once_with(Path("/tmp"),self.aid,self.tid,8787)

    def test_create_discard_primary_secret(self):
        with patch.object(picker,"admin_request",side_effect=[
                {"items":[{"name":"Development"}]},
                {"agent":{"agent_id":self.aid},"token":"secret"},
             ]) as api, patch("builtins.input",side_effect=["NewAgent","","","test","y"]):
            self.assertEqual(picker.create_agent(8787),self.aid)
            self.assertEqual(api.call_args.args[1],
                {"name":"NewAgent","role":"Developer","kind":"codex",
                 "teams":["Development"],"purpose":"test"})

    def test_reset_running_is_refused(self):
        live={"state":"busy"}
        with patch.object(picker.sys.stdin,"isatty",return_value=True), \
             patch.object(picker.sys.stdout,"isatty",return_value=True), \
             patch.object(picker,"codex_agents",return_value=[self.record]), \
             patch.object(picker,"control",return_value=live), \
             patch.object(picker.curses,"wrapper",side_effect=[("reset",(self.record,live)),("cancel",None)]), \
             patch.object(picker,"reset_stopped_binding") as reset, patch("builtins.input",return_value=""):
            self.assertIsNone(picker.choose_agent(Path("/tmp")))
            reset.assert_not_called()

    def test_terminal_escape_sequences_removed(self):
        self.assertNotIn("\x1b",picker.clean("name\x1b[31m\u202efoo"))
        self.assertNotIn("\u202e",picker.clean("name\u202efoo"))


    def test_session_keys_and_confirmation(self):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 90)
        live = {"ready": True, "state": "idle", "nonce": "current"}
        rows = [(self.record, live)]
        for key, action in ((10, "open"), (ord("s"), "stop"),
                            (ord("X"), "force_stop"), (curses.KEY_F5, "refresh")):
            screen.getch.side_effect = [key]
            self.assertEqual(picker.pick_screen(screen, rows, sessions=True), (action, rows[0]))
        screen.getch.side_effect = [ord("n"), ord("r"), ord("q")]
        self.assertEqual(picker.pick_screen(screen, rows, sessions=True), ("cancel", None))
        screen.getch.side_effect = [ord("n"), ord("y")]
        self.assertFalse(picker.confirm_stop(screen, "Developer", force=False))
        self.assertTrue(picker.confirm_stop(screen, "Developer", force=True))

    def test_session_manager_returns_after_attach_and_stop(self):
        live = {"ready": True, "state": "idle", "nonce": "current"}
        row = (self.record, live)
        attach = Mock(return_value=0)
        stop = Mock()
        with patch.object(picker, "session_rows", side_effect=[[row], [row], [row], [(self.record, None)]]), \
             patch.object(picker, "control", return_value=live), \
             patch.object(picker.curses, "wrapper", side_effect=[
                 ("open", row), ("stop", row), False, ("force_stop", row), True, ("cancel", None)
             ]) as ui:
            self.assertEqual(picker.manage_sessions(Path("/tmp"), 8787,
                attach_session=attach, stop_session=stop), 0)
            attach.assert_called_once_with(live)
            stop.assert_called_once_with(Path("/tmp"), self.aid, force=True, expected_nonce="current")
            self.assertEqual(ui.call_args.kwargs["selected_id"], self.aid)
            self.assertEqual(ui.call_args.kwargs["notice"], "Developer stopped.")

    def test_session_manager_refuses_replaced_runtime_and_stopped_session(self):
        live = {"ready": True, "state": "idle", "nonce": "old"}
        row = (self.record, live)
        attach, stop = Mock(), Mock()
        with patch.object(picker, "session_rows", return_value=[row]), \
             patch.object(picker, "control", return_value={**live, "nonce": "new"}), \
             patch.object(picker.curses, "wrapper", side_effect=[
                 ("open", row), ("stop", (self.record, None)), ("cancel", None)
             ]):
            self.assertEqual(picker.manage_sessions(Path("/tmp"), None,
                attach_session=attach, stop_session=stop), 0)
            attach.assert_not_called()
            stop.assert_not_called()
