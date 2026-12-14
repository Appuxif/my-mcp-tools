import curses
import io
from contextlib import redirect_stdout, redirect_stderr
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import uuid

from agent_network import codex_picker as picker, codex_managed, cli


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
             ]) as api, patch.object(picker,"select_teams",return_value=["Development"]), patch("builtins.input",side_effect=["NewAgent","","test","y"]):
            self.assertEqual(picker.create_agent(8787),self.aid)
            self.assertEqual(api.call_args.args[1],
                {"name":"NewAgent","role":"Developer","kind":"codex",
                 "teams":["Development"],"purpose":"test"})

    def test_invalid_agent_name_is_reprompted_before_creation(self):
        output=io.StringIO()
        with patch.object(picker,"admin_request",side_effect=[
                {"items":[{"name":"Chopper"}]},
                {"agent":{"agent_id":self.aid},"token":"secret"},
             ]) as api, patch.object(picker,"select_teams",return_value=["Chopper"]), patch("builtins.input",side_effect=[
                "Chopper Animation Expert", "Chopper-Animation-Expert",
                "Senior Animation Expert & Technical Animator", "Evaluation", "y"
             ]), redirect_stdout(output):
            self.assertEqual(picker.create_agent(8787),self.aid)
            self.assertEqual(api.call_count,2)
            self.assertEqual(api.call_args.args[1]["name"],"Chopper-Animation-Expert")
            self.assertEqual(api.call_args.args[1]["role"],"Senior Animation Expert & Technical Animator")
        self.assertIn("Agent name must be 1..64",output.getvalue())

    def test_invalid_name_can_be_cancelled_without_creation(self):
        with patch.object(picker,"admin_request",return_value={"items":[{"name":"Chopper"}]}) as api, \
             patch("builtins.input",side_effect=["invalid space", ""]), redirect_stdout(io.StringIO()):
            self.assertIsNone(picker.create_agent(8787))
            api.assert_called_once_with("/api/v1/dashboard/teams",port=8787)

    def test_codex_http_rejection_reports_status_without_response_body(self):
        output=io.StringIO()
        with patch.object(codex_managed,"state_root",return_value=Path("/tmp")), \
             patch.object(picker,"choose_agent",side_effect=cli.CLIRequestError("HTTP 409; check server before retrying")), \
             redirect_stderr(output):
            self.assertEqual(codex_managed.main(None,[]),1)
        self.assertIn("HTTP 409",output.getvalue())

    def test_team_menu_arrow_enter_selects_highlighted_team(self):
        screen=Mock();screen.getmaxyx.return_value=(24,90)
        screen.getch.side_effect=[curses.KEY_DOWN,10]
        self.assertEqual(picker.pick_team_screen(screen,["Chopper","default","My MCP Tools"],[],0),
                         ("confirm",["default"],1))

    def test_team_menu_multiselect_and_cancel(self):
        screen=Mock();screen.getmaxyx.return_value=(8,40)
        screen.getch.side_effect=[ord(" "),curses.KEY_DOWN,curses.KEY_DOWN,ord(" "),10]
        self.assertEqual(picker.pick_team_screen(screen,["Chopper","default","My MCP Tools"],[],0),
                         ("confirm",["Chopper","My MCP Tools"],2))
        screen.getch.side_effect=[27]
        self.assertEqual(picker.pick_team_screen(screen,["Chopper"],["Chopper"],0)[0],"cancel")

    def test_team_menu_new_team_is_local_until_agent_confirmed(self):
        teams=[{"name":"Chopper"},{"name":"default"}]
        with patch.object(picker.curses,"wrapper",side_effect=[
                 ("new",["Chopper"],0),("confirm",["Chopper","New Team"],2)]) as menu, \
             patch("builtins.input",side_effect=["x"*65,"New Team"]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(picker.select_teams(teams),["Chopper","New Team"])
            self.assertEqual(menu.call_args.args[1],["Chopper","default","New Team"])
            self.assertIn("Team name must be",out.getvalue())

    def test_new_team_casefold_reuses_existing_and_blank_returns(self):
        teams=[{"name":"Chopper"},{"name":"default"}]
        with patch.object(picker.curses,"wrapper",side_effect=[
                 ("new",[],1),("new",[],1),("confirm",["Chopper"],0)]) as menu, \
             patch("builtins.input",side_effect=["","cHoPpEr"]):
            self.assertEqual(picker.select_teams(teams),["Chopper"])
            self.assertEqual(menu.call_args.args[1],["Chopper","default"])

    def test_cancel_team_selection_never_creates_agent(self):
        with patch.object(picker,"admin_request",return_value={"items":[{"name":"Chopper"}]}) as api, \
             patch.object(picker,"select_teams",return_value=None), \
             patch("builtins.input",side_effect=["NewAgent",""]):
            self.assertIsNone(picker.create_agent(8787))
            api.assert_called_once_with("/api/v1/dashboard/teams",port=8787)

    def test_role_and_purpose_length_validation_reprompts(self):
        with patch.object(picker,"admin_request",side_effect=[{"items":[{"name":"Chopper"}]},
                {"agent":{"agent_id":self.aid}}]) as api, \
             patch.object(picker,"select_teams",return_value=["Chopper"]), \
             patch("builtins.input",side_effect=["NewAgent","x"*121,"Developer","x"*1001,"Purpose","y"]), \
             redirect_stdout(io.StringIO()) as out:
            self.assertEqual(picker.create_agent(8787),self.aid)
            self.assertEqual(api.call_args.args[1]["role"],"Developer")
            self.assertEqual(api.call_args.args[1]["purpose"],"Purpose")
            self.assertIn("120",out.getvalue());self.assertIn("1000",out.getvalue())

    def test_team_menu_new_row_and_limit(self):
        screen=Mock();screen.getmaxyx.return_value=(24,90)
        screen.getch.side_effect=[curses.KEY_DOWN,10]
        self.assertEqual(picker.pick_team_screen(screen,["Chopper"],[],0),("new",[],1))
        names=[f"Team {i}" for i in range(13)]
        screen.getch.side_effect=[ord(" "),ord("n"),10]
        self.assertEqual(picker.pick_team_screen(screen,names,names[:12],12),
                         ("confirm",names[:12],12))

    def test_existing_agent_name_reprompt_and_cancel_before_write(self):
        with patch.object(picker,"admin_request",return_value={"items":[{"name":"Chopper"}]}) as api, \
             patch("builtins.input",side_effect=["Taken","NewAgent","Developer","n"]), \
             patch.object(picker,"select_teams",return_value=None) as teams, redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(picker.create_agent(8787,existing_names={"Taken"}))
            self.assertIn("already registered",out.getvalue())
            teams.assert_called_once()
            api.assert_called_once_with("/api/v1/dashboard/teams",port=8787)

    def test_new_team_discarded_if_final_confirmation_declined(self):
        with patch.object(picker,"admin_request",return_value={"items":[{"name":"Chopper"}]}) as api, \
             patch.object(picker.curses,"wrapper",side_effect=[("new",[],0),("confirm",["New Team"],1)]), \
             patch("builtins.input",side_effect=["NewAgent","Developer","New Team","Purpose","n"]):
            self.assertIsNone(picker.create_agent(8787))
            api.assert_called_once_with("/api/v1/dashboard/teams",port=8787)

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
