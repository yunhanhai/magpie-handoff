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

    def test_counter_threshold_and_log(self):
        row = dict(provider="pirten-fix",host="free.pirten.com",ep="/v1/responses",
                   session=self.session,status=200,cache_read=50000,**{"in":5000})
        lines = [json.dumps(row)] * 71
        lines.extend([json.dumps({**row, **x}) for x in (
            dict(provider="xingchi"), dict(session=str(uuid4())), dict(host="other.invalid"))])
        self.log.write_text("\n".join(lines + ["incomplete"]), encoding="utf-8")
        self.assertEqual({}, self.send())
        self.assertEqual({"n":71, "tokens":55000}, self.read_state())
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
