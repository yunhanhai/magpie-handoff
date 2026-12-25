from pathlib import Path
import importlib.util
import json
import re
import sqlite3
import tempfile
import unittest
from urllib.parse import urlparse, parse_qs
from uuid import uuid4


path = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff/hooks/handoff.py"
spec = importlib.util.spec_from_file_location("handoff", path)
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)


class Hooks(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.cwd = self.home / "中文 & 项目 #2"
        self.cwd.mkdir()
        self.data = self.home / "data"
        self.log = self.home / "usage.jsonl"
        self.session = str(uuid4())
        self.turn = str(uuid4())
        self.transcript = self.home / "sessions" / "t.jsonl"
        self.transcript.parent.mkdir()
        self.meta = dict(id=self.session, cwd=str(self.cwd), originator="Codex Desktop",
                         model_provider="magpie", source="vscode", thread_source="user")
        self.write_meta()

    def write_meta(self, **values):
        self.transcript.write_text(json.dumps(dict(type="session_meta", payload={**self.meta, **values})),
                                   encoding="utf-8")

    def send(self, name="UserPromptSubmit", **values):
        event = dict(hook_event_name=name, model="pirten-fix/test", cwd=str(self.cwd),
                     session_id=self.session, transcript_path=str(self.transcript),
                     turn_id=self.turn, permission_mode="default")
        return h.handle({**event, **values}, self.home, self.data, self.log)

    def count(self, value, req=None, attempt=1, **extras):
        return self.send("PostModelRequest", request_id=req or str(uuid4()), attempt_number=attempt,
                         kind="sampling", token_usage=dict(input_tokens=value, cached_input_tokens=100000),
                         **extras)

    def read_state(self):
        db = sqlite3.connect(self.data / self.session / "counts.db")
        try:
            return json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
        finally:
            db.close()

    def test_ignore_non_pirten_and_wrong_sessions(self):
        for args in (dict(model="xingchiapi/test"), dict(model="pirten-else/test"),
                     dict(model="test"), dict(agent_id="child"), dict(session_id=str(uuid4())),
                     dict(thread_id=str(uuid4())), dict(cwd=str(self.home)), dict(turn_id="../bad")):
            self.assertEqual({}, self.send(prompt=h.MANUAL, **args))
        self.assertFalse(self.data.exists())

    def test_ignore_cli_subagent_and_non_magpie(self):
        for meta in (dict(originator="codex_cli_rs"), dict(source="cli"), dict(thread_source="subAgent"),
                     dict(model_provider="openai"), dict(originator="vscode")):
            self.write_meta(**meta)
            self.assertEqual({}, self.send(prompt=h.MANUAL))
        self.write_meta()
        folder = self.home / "tui-thread-reference-capabilities"
        folder.mkdir()
        (folder / self.session).touch()
        self.assertEqual({}, self.send(prompt=h.MANUAL))
        self.assertFalse(self.data.exists())

    def test_unique_retries_and_cache(self):
        self.count(130000, "a")
        self.count(130000, "a")
        self.count(135000, "a", 2)
        self.assertEqual({"n":2, "tokens":135000}, self.read_state())
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(180000)
        self.assertIn("hookSpecificOutput", self.send("PostToolUse"))
        self.assertEqual({}, self.send("PostToolUse"))

    def test_app_created_chat_can_handoff_again_without_inheriting_permission(self):
        self.write_meta(thread_source="agent_created_thread", session_id=self.session)
        self.count(h.TOKENS)
        alert = self.send("PostToolUse")
        self.assertIn("hookSpecificOutput", alert)
        self.assertNotIn("create_thread", str(alert))
        self.write_meta(thread_source="agent_created_thread", session_id=str(uuid4()),
                        parent_thread_id=str(uuid4()))
        self.assertEqual({}, self.send(prompt=h.ARM))

    def test_child_lifting_total_to_threshold_and_log_recovery_keep_main_input(self):
        self.count(2000)
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   session=self.session, status=200, **{"in": h.TOKENS})
        self.log.write_text("\n".join([json.dumps(row)] * (h.REQUESTS - 1)), encoding="utf-8")
        with self.transcript.open("a", encoding="utf-8") as f:
            info = dict(last_token_usage=dict(input_tokens=2000))
            f.write("\n" + json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=info))))
        self.assertEqual({}, self.send())
        self.count(350, agent_id="child")
        alert = self.send("PostToolUse")
        self.assertIn("72", alert["systemMessage"])
        self.assertEqual(2000, self.read_state()["tokens"])

    def test_post_model_request_without_optional_request_fields_is_counted(self):
        self.send("PostModelRequest", kind=None, request_id=None,
                  token_usage={"input_tokens": 1234})
        self.assertEqual({"n": 1, "tokens": 1234}, self.read_state())

    def test_post_model_request_with_unknown_kind_is_still_counted(self):
        self.send("PostModelRequest", kind="completion", request_id=None,
                  token_usage={"input_tokens": 1234})
        self.assertEqual({"n": 1, "tokens": 1234}, self.read_state())

    def test_subagent_lifecycle_is_tracked_without_taking_over_prompt_hooks(self):
        agent = "agent-1"
        self.send("SubagentStart", agent_id=agent, agent_type="explorer")
        self.assertEqual({"n": 0, "tokens": 0, "active_subagents": [agent],
                          "subagents_started": 1}, self.read_state())
        self.send("PostModelRequest", agent_id=agent, agent_type="explorer", kind=None,
                  request_id=None, token_usage={"input_tokens": 2000})
        self.assertEqual({"n": 1, "tokens": 0, "active_subagents": [agent],
                          "subagents_started": 1, "subagent_n": 1}, self.read_state())
        self.assertEqual({}, self.send("SubagentStop", agent_id=agent, agent_type="explorer"))
        self.assertEqual({"n": 1, "tokens": 0, "active_subagents": [],
                          "subagents_started": 1, "subagent_n": 1}, self.read_state())

    def test_child_transcript_shares_count_but_not_context_or_authority(self):
        self.send(prompt=h.ARM)
        self.count(h.TOKENS)
        child = str(uuid4())
        path = self.transcript.with_name("child.jsonl")
        meta = dict(self.meta, id=child, session_id=self.session, thread_source="subagent",
                    source={"subagent": {"thread_spawn": {"parent_thread_id": self.session,
                                                           "depth": 1}}})
        path.write_text(json.dumps(dict(type="session_meta", payload=meta)), encoding="utf-8")
        fields = dict(agent_id=child, agent_type="worker", transcript_path=str(path),
                      turn_id=str(uuid4()))
        for _ in range(2):
            self.assertEqual({}, self.send("SubagentStart", **fields))
            self.count(2500, "child-request", thread_id=child, **fields)
        self.assertEqual({}, self.send("PostToolUse", **fields))
        self.assertEqual({}, self.send("UserPromptSubmit", prompt=h.ARM, **fields))
        self.assertEqual({}, self.send("Stop", last_assistant_message=h.TITLE, **fields))
        state = self.read_state()
        self.assertEqual((2, h.TOKENS, 1, 1), (state["n"], state["tokens"], state["subagent_n"],
                                               state["subagents_started"]))
        self.assertEqual([child], state["active_subagents"])
        self.assertFalse((self.data / child).exists())
        alert = self.send("PostToolUse")
        self.assertIn("子代理", alert["systemMessage"])
        self.assertNotIn("create_thread", str(alert))
        self.assertNotIn("auto", self.read_state())
        self.send("SubagentStop", agent_id=child, agent_type="worker", agent_transcript_path=str(path))
        self.assertEqual([], self.read_state()["active_subagents"])

    def test_child_cannot_raise_root_token_alarm_or_use_wrong_session(self):
        self.count(1000)
        child = str(uuid4())
        self.count(200000, agent_id=child, thread_id=child)
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(500, agent_id=child, thread_id=str(uuid4()))
        self.count(500, agent_id=child, session_id=str(uuid4()))
        self.assertEqual({"n": 2, "subagent_n": 1, "tokens": 1000}, self.read_state())

    def test_child_without_a_verified_desktop_root_is_ignored(self):
        child = str(uuid4())
        self.write_meta(id=child, session_id=self.session, thread_source="subagent",
                        source={"subagent": {"thread_spawn": {"parent_thread_id": self.session}}})
        self.count(123, agent_id=child, thread_id=child)
        self.assertFalse(self.data.exists())

    def test_invalid_child_parent_is_ignored_even_when_root_exists(self):
        self.count(1000)
        child = str(uuid4())
        self.write_meta(id=child, session_id=self.session, thread_source="subagent",
                        source={"subagent": {"thread_spawn": {"parent_thread_id": str(uuid4()),
                                                               "depth": 1}}})
        self.count(123, agent_id=child, thread_id=child)
        self.assertEqual({"n": 1, "tokens": 1000}, self.read_state())

    def test_counter_threshold_and_log(self):
        row = dict(provider="pirten-fix",host="free.pirten.com",ep="/v1/responses",
                   session=self.session,status=200,cache_read=50000,**{"in":5000})
        lines = [json.dumps(row)] * 71
        lines.extend([json.dumps({**row, **x}) for x in (
            dict(provider="xingchi"), dict(session=str(uuid4())), dict(host="other.invalid"))])
        self.log.write_text("\n".join(lines + ["incomplete"]), encoding="utf-8")
        self.assertEqual({}, self.send())
        self.assertEqual({"n":71, "tokens":0}, self.read_state())
        self.assertEqual({}, self.send())
        self.count(9000)
        result = self.send("PostToolUse")
        self.assertIn("72", result["systemMessage"])
        self.assertNotIn("create_thread", str(result))

    def test_manual_roundtrip_and_no_overwrite(self):
        output = self.send(prompt=h.MANUAL, model="pirten/test")
        ctx = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(h.OPTIONAL_FIELDS[0], ctx)
        url = re.search(r"codex://[^)]+", ctx).group(0)
        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["path"], [str(self.cwd)])
        note = self.data / self.session / (self.turn + ".md")
        self.assertIn(str(note), params["prompt"][0])
        self.assertFalse(note.exists())
        self.send("Stop", last_assistant_message=h.TITLE+"\n- 下一步　继续")
        self.assertFalse(note.exists())
        text = h.TITLE + "\n" + "\n".join("- "+k+"　原文" for k in h.FIELDS)
        self.send("Stop", last_assistant_message=text)
        self.send("Stop", last_assistant_message=text.replace("原文","修改"))
        self.assertIn("原文", note.read_text(encoding="utf-8"))
        self.assertNotIn("修改", note.read_text(encoding="utf-8"))
        self.assertEqual([],list(self.cwd.iterdir()))

    def test_automatic_permission_consumed_once(self):
        self.send(prompt=h.ARM)
        self.count(181000)
        self.assertIn("create_thread", str(self.send("PostToolUse")))
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send()))

    def test_cancel_even_if_due(self):
        self.send(prompt=h.ARM)
        self.count(180001)
        self.turn = str(uuid4())
        self.assertNotIn("hookSpecificOutput", self.send(prompt=h.DISARM))
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send()))

    def test_multiline_quote_is_not_permission(self):
        self.send(prompt=h.ARM+"\n这个命令有什么作用？")
        self.count(180001)
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

    def test_plan_mode_does_not_arm(self):
        self.send(prompt=h.ARM, permission_mode="plan")
        self.count(180001)
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

    def test_stop_never_forces_an_extra_call(self):
        self.count(190000)
        self.assertEqual({"systemMessage"},set(self.send("Stop")))
        self.assertEqual([],list(self.data.rglob("*.md")))


if __name__ == "__main__":
    unittest.main()
