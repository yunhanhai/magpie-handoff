import importlib.util
import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_handoff as hooks


spec = importlib.util.spec_from_file_location(
    "recover_submit", Path(__file__).resolve().parents[1] / "scripts/recover_submit.py")
recover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recover)


class RecoverSubmit(unittest.TestCase):
    def setUp(self):
        fixture = hooks.Hooks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.f = fixture
        self.h = hooks.h
        self.turn = str(uuid4())
        fixture.relay("config", "--auto-handoff", "project")
        fixture.send(prompt="开始")
        fixture.count(1100)
        fixture.transcript = fixture.transcript.rename(fixture.transcript.with_name(fixture.session + ".jsonl"))
        self.start = dict(type="task_started", turn_id=self.turn, root_turn_id=self.turn,
                          started_at=100, collaboration_mode_kind="default",
                          turn_attribution=dict(turn_trigger="composer"))
        self.write_context()
        with closing(sqlite3.connect(fixture.home / "logs_2.sqlite")) as db:
            db.execute("CREATE TABLE logs(id INTEGER PRIMARY KEY,ts,thread_id,target,feedback_log_body)")
            db.execute("INSERT INTO logs VALUES(1,100,?,'codex_hook_timing',?)",
                       (fixture.session, 'event="UserPromptSubmit" source="plugin" plugin="pirten-handoff" '
                                         'status=Failed failed=true'))
            db.commit()
        with closing(sqlite3.connect(fixture.home / "thread_history_1.sqlite")) as db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_type,rollout_ordinal,item_json)")
            for i, turn in enumerate([fixture.turn, self.turn]):
                db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?)",
                           (fixture.session, turn, i, json.dumps(dict(content=[dict(type="text", text="继续修复")]))))
            db.commit()
        self.usage = fixture.home / ".config/magpie/usage.jsonl"
        self.usage.parent.mkdir(parents=True)
        self.usage.with_name("providers.json").write_bytes(fixture.providers.read_bytes())
        row = dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses",
                   native_session=fixture.session, status=200, upstream_status=200)
        self.usage.write_text((json.dumps(row) + "\n") * 78, encoding="utf-8")

    def write_context(self):
        with self.f.transcript.open("a", encoding="utf-8") as stream:
            stream.write("\n" + json.dumps(dict(type="event_msg", payload=self.start)) + "\n")
            stream.write(json.dumps(dict(type="turn_context", payload=dict(
                turn_id=self.turn, model="pirten-fix/test", cwd=str(self.f.cwd), disabled_plugin_ids=[]))))

    def verify(self):
        f = self.f
        with patch.object(Path, "home", return_value=f.home):
            return recover.submission(f.home, f.transcript, f.session, self.turn,
                                      "pirten-fix/test", f.cwd, self.h)

    def test_real_prompt_reconciles_once(self):
        before = self.f.read_state()
        event, legacy, usage = self.verify()
        self.assertEqual(before, self.f.read_state())
        self.assertEqual("继续修复", event["prompt"])
        result = self.h.handle(event, self.f.home, legacy, usage)
        self.assertIn("create_thread", str(result))
        self.assertEqual(78, self.f.read_state()["n"])
        self.assertEqual("offered", self.f.read_state()["handoff_state"])
        with self.assertRaises(ValueError):
            self.verify()

    def test_cached_release_must_match_and_never_falls_back_on_drift(self):
        home = self.f.home
        plugin = home / "source"
        cache = home / "plugins/cache/handoff-local/pirten-handoff"
        current, old = cache / "0.4.2", cache / "0.4.1"
        expected = {}
        for name in recover.REVIEWED_041:
            for root in (plugin, old):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b'{"version":"0.4.2"}' if root == plugin else b"old")
            expected[name] = hashlib.sha256(b"old").hexdigest()
        with patch.object(recover, "REVIEWED_041", expected):
            self.assertEqual(old, recover.installed_plugin(home, plugin))
            (old / "hooks/handoff.py").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                recover.installed_plugin(home, plugin)
            (old / "hooks/handoff.py").write_bytes(b"old")
            for name in expected:
                (current / name).parent.mkdir(parents=True, exist_ok=True)
                (current / name).write_bytes((plugin / name).read_bytes())
            self.assertEqual(current, recover.installed_plugin(home, plugin))
            (current / "hooks/handoff.py").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                recover.installed_plugin(home, plugin)

    def test_status_limits_failure_diagnostics_to_this_thread_and_plugin(self):
        with closing(sqlite3.connect(self.f.home / "logs_2.sqlite")) as db:
            failure = 'event="Stop" plugin="pirten-handoff" status=Failed failed=true'
            for tid, message in ((str(uuid4()), failure), (self.f.session, failure.replace("pirten", "other")),
                                 (self.f.session, failure.replace("Failed", "Completed"))):
                db.execute("INSERT INTO logs(ts,thread_id,target,feedback_log_body) "
                           "VALUES(101,?,'codex_hook_timing',?)", (tid, message))
            db.commit()
        before = self.f.read_state()
        status = self.f.relay("status")
        self.assertEqual(1, status["logged_hook_failures"])
        self.assertEqual("UserPromptSubmit", status["last_failed_hook"])
        self.assertNotIn("failed=true", str(status))
        self.assertEqual(before, self.f.read_state())
        (self.f.home / "logs_2.sqlite").write_bytes(b"unreadable")
        self.assertNotIn("logged_hook_failures", self.f.relay("status"))

    def test_no_recovery_for_plan_finished_or_stale_turn(self):
        self.start["collaboration_mode_kind"] = "plan"
        self.write_context()
        with self.assertRaises(ValueError):
            self.verify()
        self.start["collaboration_mode_kind"] = "default"
        self.write_context()
        with self.f.transcript.open("a", encoding="utf-8") as stream:
            stream.write('\n{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        with self.assertRaises(ValueError):
            self.verify()

    def test_no_recovery_without_matching_failure_or_threshold(self):
        self.usage.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "预警"):
            self.verify()
        with closing(sqlite3.connect(self.f.home / "logs_2.sqlite")) as db:
            db.execute("UPDATE logs SET ts=90")
            db.commit()
        with self.assertRaisesRegex(ValueError, "失败记录"):
            self.verify()

    def test_no_replay_of_control_messages_or_cancellation(self):
        with closing(sqlite3.connect(self.f.home / "thread_history_1.sqlite")) as db:
            for text in (self.h.DISARM, self.h.ARM, self.h.MANUAL):
                db.execute("UPDATE thread_items SET item_json=? WHERE rollout_ordinal=1",
                           (json.dumps(dict(content=[dict(type="text", text=text)])),))
                db.commit()
                with self.assertRaisesRegex(ValueError, "控制指令"):
                    self.verify()
        self.f.send(prompt=self.h.DISARM)
        with self.assertRaisesRegex(ValueError, "取消"):
            self.verify()

    def test_other_project_or_new_input_refuses_recovery(self):
        self.f.relay("config", "--auto-handoff", "off")
        with self.assertRaisesRegex(ValueError, "项目"):
            self.verify()
        self.f.relay("config", "--auto-handoff", "project")
        with closing(sqlite3.connect(self.f.home / "thread_history_1.sqlite")) as db:
            db.execute("UPDATE thread_items SET turn_id=? WHERE rollout_ordinal=1", (str(uuid4()),))
            db.commit()
        with self.assertRaisesRegex(ValueError, "更新"):
            self.verify()
