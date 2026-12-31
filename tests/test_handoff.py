from pathlib import Path
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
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
        self.legacy = self.home / "data"
        self.state = self.home / "state"
        key = "AGENT_SKILL_STATE_DIR"
        if key in os.environ:
            self.addCleanup(os.environ.__setitem__, key, os.environ[key])
        else:
            self.addCleanup(os.environ.pop, key, None)
        os.environ[key] = str(self.state)
        self.data = h.project_dir(self.home, self.cwd)
        self.log = self.home / "usage.jsonl"
        self.providers = self.log.with_name("providers.json")
        self.providers.write_text(json.dumps(dict(providers=[
            dict(id=key, responses="https://api.pirten.com/v1") for key in ("pirten", "pirten-fix")
        ])), encoding="utf8")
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
        return h.handle({**event, **values}, self.home, self.legacy, self.log)

    def relay(self, *args, ok=True, cwd=None):
        script = path.parents[1] / "skills/pirten-handoff/scripts/relay.py"
        env = dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.session,
                   HOME=str(self.home), USERPROFILE=str(self.home))
        r = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(script), *args],
                           cwd=cwd or self.cwd, env=env, capture_output=True, timeout=10)
        self.assertEqual(int(not ok), r.returncode, r.stderr.decode())
        return json.loads(r.stdout if ok else r.stderr)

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

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_extended_desktop_paths_share_the_existing_counter(self):
        extended = "\\\\?\\"
        fields = dict(cwd=extended + str(self.cwd),
                      transcript_path=extended + str(self.transcript))
        self.assertEqual(self.data, h.project_dir(self.home, fields["cwd"]))
        self.send(prompt="核对桌面事件归属", **fields)
        self.count(1250, **fields)
        self.send("PostToolUse", **fields)
        self.count(1400)
        observed = self.relay("status")
        self.assertEqual(2, observed["identified_hook_requests"])
        self.assertEqual(self.turn, observed["user_turn"])
        self.assertEqual(1, observed["hooks"]["PostToolUse"]["runs"])
        self.assertEqual(1400, observed["input_tokens"])

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_extended_paths_retain_session_and_state_boundaries(self):
        extended = "\\\\?\\"
        outside = self.home / "sessions-other" / "copy.jsonl"
        outside.parent.mkdir()
        outside.write_bytes(self.transcript.read_bytes())
        self.send(prompt=h.MANUAL, transcript_path=extended + str(outside))
        self.assertFalse(self.data.exists())
        os.environ["AGENT_SKILL_STATE_DIR"] = str(self.cwd / "state")
        with self.assertRaisesRegex(ValueError, "项目目录内"):
            self.send(prompt=h.MANUAL, cwd=extended + str(self.cwd))
        self.assertFalse((self.cwd / "state").exists())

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

    def test_hook_uses_codex_config_state_dir_without_shell_environment(self):
        os.environ.pop("AGENT_SKILL_STATE_DIR", None)
        self.state = self.home / "config state"
        (self.home / "config.toml").write_text(
            "[shell_environment_policy.set]\n"
            f"AGENT_SKILL_STATE_DIR = '{self.state}'\n",
            encoding="utf-8",
        )
        settings = self.state / "magpie-handoff" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"auto_handoff":"all"}', encoding="utf-8")
        expected = h.project_dir(self.home, self.cwd) / self.session / "counts.db"
        self.send(prompt="继续处理原任务")
        self.count(h.TOKENS)
        alert = self.send("PostToolUse")
        self.assertIn("create_thread", str(alert))
        self.assertTrue(expected.is_file())
        self.assertFalse((self.home / "magpie-handoff").exists())

    def test_subprocess_hook_uses_default_legacy_root_without_plugin_data(self):
        os.environ.pop("AGENT_SKILL_STATE_DIR", None)
        (self.home / "config.toml").write_text(
            "[shell_environment_policy.set]\n"
            f"AGENT_SKILL_STATE_DIR = '{self.state}'\n",
            encoding="utf-8",
        )
        event = dict(hook_event_name="UserPromptSubmit", model="pirten-fix/test",
                     cwd=str(self.cwd), session_id=self.session,
                     transcript_path=str(self.transcript), turn_id=self.turn,
                     permission_mode="default", prompt="测试 Hook")
        env = dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.session)
        env.pop("PLUGIN_DATA", None)
        env.update(USERPROFILE=str(self.home), HOME=str(self.home))
        route = self.home / ".config/magpie/providers.json"
        route.parent.mkdir(parents=True)
        route.write_bytes(self.providers.read_bytes())
        output = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", "-B", str(path)],
            input=json.dumps(event).encode(), env=env, cwd=self.cwd,
            capture_output=True, timeout=5,
        )
        self.assertEqual(0, output.returncode, output.stderr.decode())
        self.assertEqual(b"", output.stderr)
        self.assertEqual({}, json.loads(output.stdout))
        expected = h.project_dir(self.home, self.cwd) / self.session / "counts.db"
        self.assertTrue(expected.is_file())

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

    def claimed_delegation(self, intake=None, repo="."):
        mode = ("--continue-mode", "both", "--continue-on-stop", "bounded") if intake else ("--continue-mode", "user")
        self.relay("config", "--auto-handoff", "project", *mode)
        self.send(prompt=intake or "完成原任务")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        source, parent = self.session, self.turn
        target = str(uuid4())
        note = self.data / source / (str(uuid4()) + ".md")
        body = "\n".join("- " + k + "　已核对" for k in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, source, note.stem, body, repo=repo)
        args = ("--file", str(note), "--sha256", saved["sha256"])
        self.relay("dispatch", *args)
        self.relay("dispatch", *args, "--created", target)
        self.session, self.turn = target, str(uuid4())
        self.relay("check", *args, "--claim")
        self.meta.update(id=target, thread_source="agent_created_thread", session_id=target)
        self.transcript = self.transcript.with_name("rollout-" + target + ".jsonl")
        self.write_meta()
        start = dict(type="task_started", turn_id=self.turn, collaboration_mode_kind="default",
                     turn_attribution=dict(turn_trigger="app_tool_create_thread",
                                           parent_turn_id=parent, turn_id=self.turn))
        ctx = dict(turn_id=self.turn, model="pirten-fix/test", cwd=str(self.cwd), disabled_plugin_ids=[])
        creation = dict(type="function_call_output", namespace="codex_app", name="create_thread",
                        output=f"<codex_delegation>\n  <source_thread_id>{source}</source_thread_id>\n"
                               f"  <input>{saved['prompt']}</input>\n</codex_delegation>")
        with self.transcript.open("a", encoding="utf-8") as stream:
            for kind, payload in (("event_msg", start), ("turn_context", ctx), ("response_item", creation)):
                stream.write("\n" + json.dumps(dict(type=kind, payload=payload)))
        return note

    def test_delegated_first_turn_without_submit_can_dispatch_once(self):
        self.claimed_delegation()
        self.count(h.TOKENS)
        event = dict(hook_event_name="PostToolUse", model="pirten-fix/test", cwd=str(self.cwd),
                     session_id=self.session, transcript_path=str(self.transcript),
                     turn_id=self.turn, permission_mode="default")
        env = dict(os.environ, CODEX_HOME=str(self.home), PLUGIN_DATA=str(self.legacy),
                   USERPROFILE=str(self.home), HOME=str(self.home))
        route = self.home / ".config/magpie/providers.json"
        route.parent.mkdir(parents=True)
        route.write_bytes(self.providers.read_bytes())
        output = subprocess.check_output([sys.executable, "-I", "-B", str(path)],
                                         input=json.dumps(event).encode(), env=env, cwd=self.cwd, timeout=5)
        self.assertIn("create_thread", json.loads(output)["hookSpecificOutput"]["additionalContext"])
        state = self.read_state()
        self.assertNotIn("user_turn", state)
        self.assertNotIn("auto", state)
        self.assertEqual(self.turn, state["delegated_turn"])
        self.assertEqual({}, self.send("PostToolUse"))
        self.relay("arm", "--turn", self.turn, "--model", "pirten-fix/test", ok=False)
        note = self.data / self.session / (str(uuid4()) + ".md")
        body = "\n".join("- " + k + "　已核对" for k in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, self.session, note.stem, body)
        args = ("dispatch", "--file", str(note), "--sha256", saved["sha256"])
        self.assertEqual("reserved", self.relay(*args)["handoff_state"])
        self.relay(*args, ok=False)

    def test_second_handoff_keeps_incoming_and_outgoing_receipts_separate(self):
        self.claimed_delegation()
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        source, target = self.session, str(uuid4())
        note = self.data / source / (str(uuid4()) + ".md")
        body = "\n".join("- " + key + "　已核对" for key in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, source, note.stem, body)
        args = ("--file", str(note), "--sha256", saved["sha256"])
        self.relay("dispatch", *args)
        state = self.relay("status")
        self.assertIsNone(state["target_thread"])
        self.assertEqual("unconfirmed", state["takeover"])
        self.assertEqual("verified", state["incoming_takeover"])
        self.session = target
        self.relay("check", *args, "--claim")
        self.session = source
        self.assertEqual("pending_confirmation", self.relay("status")["takeover"])
        self.relay("dispatch", *args, "--created", target)
        self.assertEqual("claimed", self.relay("status")["takeover"])
        note.with_suffix(".claimed").write_bytes(b"\\xff" + b"!" * 256)
        self.assertEqual("receipt_mismatch", self.relay("status")["takeover"])

    def test_pre_rename_delegation_keeps_the_original_receipt_checks(self):
        note = self.claimed_delegation()
        original = self.transcript.read_text(encoding="utf8")
        self.assertIn("$pirten-handoff", original)
        self.transcript.write_text(original.replace("$pirten-handoff", "$magpie-handoff"), encoding="utf8")
        self.assertTrue(h.verified_delegation(self.home, self.cwd, self.session, self.transcript))
        note.with_suffix(".claimed").write_text(str(uuid4()), encoding="ascii")
        self.assertFalse(h.verified_delegation(self.home, self.cwd, self.session, self.transcript))

    def test_delegation_stop_checks_receipt_and_new_turn(self):
        note = self.claimed_delegation()
        self.count(h.TOKENS)
        receipt = note.with_suffix(".claimed")
        receipt.write_text(str(uuid4()), encoding="ascii")
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试"))
        receipt.write_text(self.session, encoding="ascii")
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试",
                                               turn_id=str(uuid4())))
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试",
                                               permission_mode="plan"))
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试",
                                               model="pirten-fix/other"))
        self.assertEqual("block", self.send("Stop", last_assistant_message="仍待测试")["decision"])
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试"))

    def test_delegation_requires_persistent_policy_and_unchanged_source(self):
        note = self.claimed_delegation()
        self.count(h.TOKENS)
        self.relay("config", "--auto-handoff", "off")
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试"))
        self.relay("config", "--auto-handoff", "project")
        note.write_bytes(note.read_bytes() + b"!")
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

    def test_delegation_never_replaces_user_input_or_stale_parent(self):
        self.claimed_delegation()
        self.count(h.TOKENS)
        saved = self.transcript.read_text(encoding="utf-8")
        records = [json.loads(line) for line in saved.splitlines()]
        for index, changes in (
                (1, dict(turn_attribution=dict(turn_id=self.turn, turn_trigger="app_tool_create_thread",
                                               parent_turn_id=str(uuid4())))),
                (2, dict(disabled_plugin_ids=["pirten-handoff@handoff-local"])),
                (3, dict(name="other"))):
            modified = [json.loads(line) for line in saved.splitlines()]
            modified[index]["payload"].update(changes)
            self.transcript.write_text("\n".join(map(json.dumps, modified)), encoding="utf-8")
            self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试"))
        records.append(dict(type="event_msg", payload=dict(type="item_completed", item=dict(type="UserMessage"))))
        self.transcript.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="仍待测试"))
        self.transcript.write_text(saved, encoding="utf-8")
        self.assertIn("已取消", self.send(prompt=h.DISARM)["systemMessage"])
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

    def test_no_submit_log_credit_cannot_trigger_early(self):
        self.claimed_delegation()
        for _ in range(h.REQUESTS - 2):
            self.count(1100)
        row = dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200, upstream_status=200)
        self.log.write_text((json.dumps(row) + "\n") * (h.REQUESTS - 1), encoding="utf-8")
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(1200)
        self.assertEqual(h.REQUESTS - 1, self.relay("status")["requests"])
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(1300)
        self.assertIn("create_thread", str(self.send("PostToolUse")))
        self.assertEqual(h.REQUESTS, self.read_state()["n"])

    def test_legacy_delegation_needs_real_alert_and_independent_count(self):
        self.claimed_delegation()
        args = ("delegated", "--transcript", str(self.transcript))
        for _ in range(h.REQUESTS - 1):
            self.count(1100)
        before = self.read_state()
        self.assertFalse(self.relay(*args)["due"])
        self.relay(*args, "--offer", ok=False)
        self.assertEqual(before, self.read_state())
        # 0.4.1 could display its manual alert one request too early.
        with sqlite3.connect(self.data / self.session / "counts.db") as db:
            stale = dict(before, n=h.REQUESTS, asked=self.turn)
            db.execute("UPDATE state SET data=?", (json.dumps(stale),))
        db.close()
        self.assertFalse(self.relay(*args)["due"])
        self.relay(*args, "--offer", ok=False)
        self.count(1200)
        self.assertTrue(self.relay(*args)["due"])
        self.relay("config", "--auto-handoff", "off")
        self.relay(*args, "--offer", ok=False)
        self.relay("config", "--auto-handoff", "project")
        confirmed = self.relay(*args, "--offer")
        self.assertEqual("offered", confirmed["handoff_state"])
        self.assertEqual(h.REQUESTS, confirmed["verified_requests"])
        self.relay(*args, "--offer", ok=False)
        self.assertNotIn("user_turn", self.read_state())
        self.assertEqual(h.REQUESTS + 1, self.read_state()["n"])

    def test_legacy_delegation_rejects_ended_turn_and_unconfirmed_input(self):
        self.claimed_delegation()
        args = ("delegated", "--transcript", str(self.transcript))
        self.count(h.TOKENS)
        self.relay(*args, "--offer", ok=False)
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write('\n{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        self.relay(*args, ok=False)
        self.assertEqual("idle", self.relay("status")["handoff_state"])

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
        self.assertIn("78", alert["systemMessage"])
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
        lines = [json.dumps(row)] * (h.REQUESTS - 1)
        lines.extend([json.dumps({**row, **x}) for x in (
            dict(provider="xingchi"), dict(session=str(uuid4())), dict(host="other.invalid"))])
        self.log.write_text("\n".join(lines + ["incomplete"]), encoding="utf-8")
        self.assertEqual({}, self.send())
        self.assertEqual({"n":h.REQUESTS - 1, "tokens":0, "user_turn":self.turn,
                          "user_model":"pirten-fix/test", "successful":h.REQUESTS - 1,
                          "errors":0}, self.read_state())
        self.assertEqual({}, self.send())
        self.count(9000)
        result = self.send("PostToolUse")
        self.assertIn("78", result["systemMessage"])
        self.assertNotIn("create_thread", str(result))

    def test_manual_roundtrip_and_no_overwrite(self):
        output = self.send(prompt=h.MANUAL, model="pirten/test")
        ctx = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(h.OPTIONAL_FIELDS[0], ctx)
        url = re.search(r"codex://[^)]+", ctx).group(0)
        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["path"], [str(self.cwd)])
        note = self.data / self.session / (self.turn + ".md")
        self.assertEqual(str(note.parent), self.relay("status")["directory"])
        self.assertFalse(self.legacy.exists())
        ref = f"{self.session}/{self.turn}"
        self.assertEqual([f"$pirten-handoff resume --ref {ref}"], params["prompt"])
        self.assertTrue(params["prompt"][0].isascii())
        self.assertNotIn("%E", url.split("&prompt=")[1])
        self.assertFalse(note.exists())
        self.send("Stop", last_assistant_message=h.TITLE+"\n- 下一步　继续")
        self.assertFalse(note.exists())
        text = h.TITLE + "\n" + "\n".join("- "+k+"　原文" for k in h.FIELDS)
        text += "\n- 阶段进展　早期要求已回顾\n- 近期关键操作　已完成测试"
        fallback = self.send("Stop", last_assistant_message=text + "\n[打开同目录的新对话](" + url + "%E6 摘要)")
        safe_url = fallback["systemMessage"].splitlines()[-1]
        repaired = parse_qs(urlparse(safe_url).query, errors="strict")["prompt"][0]
        self.assertTrue(repaired.startswith(params["prompt"][0] + " --sha256 "))
        self.assertEqual(str(note), self.relay("check", "--ref", ref, "--sha256", repaired.split()[-1])["file"])
        self.send("Stop", last_assistant_message=text.replace("原文","修改"))
        self.assertIn("原文", note.read_text(encoding="utf-8"))
        self.assertNotIn("修改", note.read_text(encoding="utf-8"))
        self.assertEqual([],list(self.cwd.iterdir()))

    def test_continue_legacy_counter_without_splitting_new_handoffs(self):
        self.count(2026)
        old = self.legacy / self.session
        old.mkdir(parents=True)
        (self.data / self.session / "counts.db").rename(old / "counts.db")
        self.count(2027)
        self.assertFalse((self.data / self.session / "counts.db").exists())
        with sqlite3.connect(old / "counts.db") as db:
            state = json.loads(db.execute("SELECT data FROM state").fetchone()[0])
        db.close()
        self.assertEqual(2, state["n"])
        self.send(prompt=h.MANUAL)
        text = h.TITLE + "\n" + "\n".join("- "+k+"　内容" for k in h.FIELDS)
        text += "\n- 阶段进展　早期要求已回顾\n- 近期关键操作　已完成测试"
        self.send("Stop", last_assistant_message=text)
        self.assertTrue((self.data / self.session / (self.turn + ".md")).is_file())
        self.assertFalse(list(old.glob("*.md")))

    def test_verified_turn_approval_is_scoped_and_consumed_once(self):
        self.send(prompt="本会话达到阈值可以自动建聊一次")
        self.assertFalse(self.relay("status")["automatic"])
        args = ("arm", "--turn", self.turn, "--model", "pirten-fix/test")
        self.relay(*args, cwd=self.home, ok=False)
        self.relay(*args[:-1], "pirten/other", ok=False)
        self.relay("arm", "--turn", str(uuid4()), "--model", args[-1], ok=False)
        self.assertTrue(self.relay(*args)["automatic"])
        self.relay(*args, ok=False)
        self.count(h.TOKENS)
        alert = str(self.send("PostToolUse"))
        self.assertIn("create_thread", alert)
        self.assertIn(self.turn, alert)
        self.assertIn("read_thread", alert)
        self.assertFalse(self.relay("status")["automatic"])
        self.relay(*args, ok=False)
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send()))

    def test_revoked_or_plan_permission_cannot_be_reused(self):
        args = ("arm", "--turn", self.turn, "--model", "pirten-fix/test")
        self.send(permission_mode="plan")
        self.relay(*args, ok=False)
        self.turn = str(uuid4())
        self.send()
        args = ("arm", "--turn", self.turn, "--model", "pirten-fix/test")
        self.relay(*args)
        self.turn = str(uuid4())
        self.send(prompt=h.DISARM)
        self.relay(*args, ok=False)
        self.assertFalse(self.relay("status")["automatic"])
        self.count(h.TOKENS)
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

    def test_automatic_permission_consumed_once(self):
        self.send(prompt=h.ARM)
        self.relay("arm", "--turn", self.turn, "--model", "pirten-fix/test", ok=False)
        self.count(181000)
        self.assertIn("create_thread", str(self.send("PostToolUse")))
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send()))

    def test_status_distinguishes_persistent_and_one_time_authorization(self):
        self.relay("config", "--auto-handoff", "all")
        self.send(prompt="修复并验证")
        persistent = self.relay("status")
        self.assertEqual("persistent", persistent["authorization_mode"])
        self.assertEqual("all", persistent["authorization_scope"])
        self.turn = str(uuid4())
        self.send(prompt=h.ARM)
        one_time = self.relay("status")
        self.assertEqual("one_time", one_time["authorization_mode"])
        self.assertTrue(one_time["one_time_authorized"])
        self.assertEqual(self.turn, one_time["authorization_turn"])
        self.turn = str(uuid4())
        self.send(prompt=h.DISARM)
        disabled = self.relay("status")
        self.assertEqual("disabled", disabled["authorization_mode"])
        self.assertFalse(disabled["one_time_authorized"])

    def test_model_change_before_threshold_clears_grant(self):
        self.send()
        self.relay("arm", "--turn", self.turn, "--model", "pirten-fix/test")
        self.send("PostToolUse", model="pirten/other")
        self.assertFalse(self.relay("status")["automatic"])
        self.count(h.TOKENS)
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))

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

    def test_continue_prompt_is_opt_in_and_only_adds_model_context(self):
        self.addCleanup(os.environ.pop, "PIRTEN_HANDOFF_CONTINUE_MODE", None)
        os.environ["PIRTEN_HANDOFF_CONTINUE_MODE"] = "user"
        result = self.send(prompt="请进行深度思考后继续")
        self.assertIn("首个未完成步骤", result["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("codex://threads/new", str(result))

    def test_normal_mode_only_reminds_after_stop_and_does_not_fake_a_message(self):
        self.addCleanup(os.environ.pop, "PIRTEN_HANDOFF_CONTINUE_MODE", None)
        os.environ["PIRTEN_HANDOFF_CONTINUE_MODE"] = "normal"
        result = self.send("Stop")
        self.assertIn("请进行深度思考后继续", result["systemMessage"])
        self.assertNotIn("hookSpecificOutput", result)

    def test_explicit_continue_with_thread_link_and_no_quoted_instructions(self):
        self.relay("config", "--continue-mode", "user")
        url = "codex://threads/" + str(uuid4())
        for prompt in (url + "   请完美的继续下去", "请完美继续" + url, "请继续下去！",
                       "请进行深度思考后继续下一步", "继续", "继续下一步。"):
            result = self.send(prompt=prompt)
            ctx = result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("首个未完成步骤", ctx)
            if url in prompt:
                self.assertIn("read_thread", ctx)
                self.assertIn(url, ctx)
        for prompt in ("只是想了解“请继续”有什么作用？", "请继续吗？", "请继续，先别执行",
                       "不要继续下一步", "请继续\n停止操作", url, url + " 请继续 " + url):
            self.assertEqual({}, self.send(prompt=prompt), prompt)
        self.assertFalse(self.relay("status")["automatic"])

    def test_log_arriving_before_same_hook_does_not_trigger_at_77(self):
        self.relay("config", "--auto-handoff", "project")
        self.send(prompt="继续验证")
        for _ in range(h.REQUESTS - 2):
            self.count(1200)
        row = dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200, upstream_status=200)
        self.log.write_text((json.dumps(row) + "\n") * (h.REQUESTS - 1), encoding="utf-8")
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual(h.REQUESTS - 1, self.read_state()["n"])
        self.count(1300, "late")
        self.count(1300, "late")
        status = self.relay("status")
        self.assertEqual((h.REQUESTS - 1, h.REQUESTS - 1, 1),
                         (status["identified_hook_requests"], status["requests"],
                          status["requests_remaining"]))
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="验证中"))
        self.assertEqual(h.REQUESTS - 1, self.read_state()["n"])
        self.count(1400, "next")
        self.assertIn("create_thread", str(self.send("PostToolUse")))
        self.assertEqual(h.REQUESTS, self.read_state()["n"])
        self.assertEqual({}, self.send("PostToolUse"))

    def test_multiple_late_events_and_new_turn_after_log_rotation(self):
        self.send(prompt="工作")
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   session=self.session, status=200)
        self.log.write_text((json.dumps(row) + "\n") * 4, encoding="utf-8")
        self.send("PostToolUse")
        self.count(1100)
        self.send("PostToolUse")
        self.log.unlink()
        self.count(1200)
        self.send("Stop", last_assistant_message="检查")
        self.assertEqual(4, self.read_state()["n"])
        self.turn = str(uuid4())
        self.send(prompt="继续")
        self.count(1300)
        self.send("PostToolUse")
        self.assertEqual(5, self.read_state()["n"])
        status = self.relay("status")
        self.assertEqual((3, 5), (status["identified_hook_requests"], status["requests"]))

    def test_current_turn_routes_refresh_at_tool_and_stop(self):
        self.send(prompt="工作")
        self.count(400)
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200)
        rows = [dict(row, status=520)] + [row] * (h.REQUESTS - 1)
        self.log.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        alert = self.send("PostToolUse")
        self.assertIn("成功 77 次，错误 1 次", alert["systemMessage"])
        self.assertIn("78", alert["systemMessage"])
        self.assertNotIn("旧会话出现供应商拒绝", str(alert))
        self.assertEqual({}, self.send("PostToolUse"))
        self.log.write_text("\n".join(map(json.dumps, rows + [row] * 24)), encoding="utf-8")
        self.send("Stop", last_assistant_message="结束")
        state = self.read_state()
        self.assertEqual((102, 101, 1), (state["n"], state["successful"], state["errors"]))
        self.assertFalse(state.get("hard_stop"))

    def test_provider_thresholds_apply_to_matching_hook_and_status_only(self):
        settings = Path(self.relay("config", "--continue-mode", "user")["file"])
        settings.write_text(json.dumps({"thresholds": {"pirten": {"requests": 2, "tokens": 55000},
                                                       "pirten-fix": {"tokens": -1}}}), encoding="utf-8")
        self.send(prompt="开始")
        self.count(200)
        self.count(201)
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual(h.TOKENS, self.relay("status")["token_threshold"])
        self.turn = str(uuid4())
        result = self.send(model="pirten/test")
        self.assertIn("交接提醒", result["systemMessage"])
        info = self.relay("status")
        self.assertEqual((2, 55000, 0), (info["request_threshold"], info["token_threshold"],
                                          info["requests_remaining"]))

    def test_during_legacy_project_stays_scoped_until_explicit_all(self):
        config = self.relay("config", "--continue-during", "project")
        path = Path(config["file"])
        data = json.loads(path.read_bytes())
        data.pop("continue_during", None)
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual("project", self.relay("status")["continue_during"])
        self.assertEqual("off", self.relay("status", cwd=self.home)["continue_during"])
        self.relay("config", "--continue-during", "off", cwd=self.home)
        self.assertEqual("project", self.relay("status")["continue_during"])
        self.relay("config", "--continue-during", "all")
        self.assertEqual("all", self.relay("status", cwd=self.home)["continue_during"])
        data.update(continue_during="off")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual("off", self.relay("status")["continue_during"])

    def test_during_all_projects_keeps_independent_chat_counters(self):
        self.relay("config", "--continue-during", "project", "--auto-handoff", "project")
        config = self.relay("config", "--continue-during", "all", "--auto-handoff", "all",
                            "--continue-mode", "user")
        settings = json.loads(Path(config["file"]).read_bytes())
        self.assertNotIn("continue_during_project", settings)
        self.assertNotIn("auto_project", settings)
        first = self.cwd
        second = self.home / "其他项目"
        second.mkdir()
        folders = []
        for cwd in (first, second):
            self.cwd = cwd
            self.meta["cwd"] = str(cwd)
            self.write_meta()
            status = self.relay("status")
            self.assertEqual(("all", "all", "user"), tuple(status[k] for k in (
                "continue_during", "auto_handoff", "continue_mode")))
            self.assertFalse(status["observed"])
            folders.append(status["directory"])
            self.send(prompt="验证")
            for _ in range(28):
                self.count(1000)
            self.assertIn("继续", self.send("PostToolUse")["systemMessage"])
            self.assertEqual({}, self.send("PostToolUse"))
            self.assertEqual(28, self.relay("status")["last_during_request"])
            self.count(h.TOKENS)
            self.assertIn("create_thread", str(self.send("PostToolUse")))
        self.assertNotEqual(*folders)
        self.relay("config", "--continue-during", "project")
        self.assertEqual("off", self.relay("status", cwd=first)["continue_during"])
        self.assertEqual("project", self.relay("status")["continue_during"])
        self.relay("config", "--continue-during", "all")
        self.relay("config", "--continue-during", "off", cwd=first)
        self.assertEqual("off", self.relay("status")["continue_during"])
        self.assertEqual("all", self.relay("status")["auto_handoff"])

    def test_during_project_reminds_mid_task_without_a_continue_prompt(self):
        self.relay("config", "--continue-mode", "user")
        self.send(prompt="修复导入并验证")
        self.count(1000)
        self.assertEqual({}, self.send("PostToolUse"))
        result = self.relay("config", "--continue-during", "project")
        self.assertEqual(("project", "user", "off", "off"), tuple(result[k] for k in (
            "continue_during", "continue_mode", "continue_on_stop", "auto_handoff")))
        self.assertEqual("off", self.relay("status", cwd=self.home)["continue_during"])
        for _ in range(26):
            self.count(1000)
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(1000)
        hint = self.send("PostToolUse")
        self.assertEqual("PostToolUse", hint["hookSpecificOutput"]["hookEventName"])
        self.assertIn("下一步", hint["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("decision", hint)
        self.assertNotIn("create_thread", str(hint))
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual({}, self.send("Stop", last_assistant_message="已完成"))
        status = self.relay("status")
        self.assertEqual(self.turn, status["last_during_turn"])
        self.assertEqual(28, status["requests"])
        self.assertEqual(28, status["last_during_request"])
        self.assertFalse(status["automatic"])
        self.turn = str(uuid4())
        self.send(prompt="再验证边界")
        self.count(1000)
        self.assertEqual({}, self.send("PostToolUse"))
        self.relay("config", "--continue-during", "off")
        self.assertEqual("off", self.relay("status")["continue_during"])
        self.turn = str(uuid4())
        self.send(prompt="继续验证")
        self.assertEqual({}, self.send("PostToolUse"))

    def test_during_defers_to_plan_cancellation_failure_and_handoff(self):
        self.relay("config", "--continue-during", "project", "--auto-handoff", "project")
        self.send(prompt="只做计划", permission_mode="plan")
        for _ in range(28):
            self.count(500)
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.send(prompt=h.DISARM)
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.send(prompt="修复")
        self.count(500, status="cancelled")
        self.assertEqual({}, self.send("PostToolUse"))
        self.turn = str(uuid4())
        self.send(prompt="验证")
        self.count(h.TOKENS)
        self.assertIn("交接", self.send("PostToolUse")["systemMessage"])
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertIsNone(self.relay("status")["last_during_turn"])

    def test_during_claimed_turn_waits_for_receipt_then_yields_to_auto_handoff(self):
        note = self.claimed_delegation()
        self.relay("config", "--continue-during", "project")
        for _ in range(28):
            self.count(700)
        receipt = note.with_suffix(".claimed")
        receipt.write_text(str(uuid4()), encoding="ascii")
        self.assertEqual({}, self.send("PostToolUse"))
        receipt.write_text(self.session, encoding="ascii")
        self.assertIn("下一步", self.send("PostToolUse")["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("user_turn", self.read_state())
        self.assertEqual({}, self.send("PostToolUse"))
        self.count(h.TOKENS)
        self.assertIn("create_thread", str(self.send("PostToolUse")))

    def test_during_exact_count_never_catches_up_after_plan_or_missing_tool(self):
        self.relay("config", "--continue-during", "project")
        self.send(prompt="核对并继续处理")
        for _ in range(28):
            self.count(500)
        self.assertEqual({}, self.send("PostToolUse", permission_mode="plan"))
        for _ in (29, 30):
            self.count(500)
            self.assertEqual({}, self.send("PostToolUse"))
        status = self.relay("status")
        self.assertEqual((28, 28, None), (status["during_start"], status["during_end"],
                                          status["last_during_request"]))

    def test_during_no_replay_at_28_after_user_starts_another_turn(self):
        self.relay("config", "--continue-during", "all")
        self.send(prompt="完成本次任务")
        for _ in range(28):
            self.count(500)
        self.assertEqual({}, self.send("Stop", last_assistant_message="已完成"))
        self.turn = str(uuid4())
        self.send(prompt="下一件事")
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertIsNone(self.relay("status")["last_during_request"])

    def test_during_window_skips_old_chats_and_stopped_requests(self):
        self.relay("config", "--continue-during", "project")
        self.send(prompt="先暂停")
        for _ in range(28):
            self.count(500)
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual({}, self.send("Stop", last_assistant_message="暂停"))
        self.turn = str(uuid4())
        self.send(prompt="继续处理")
        for _ in range(3):
            self.count(500)
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertIsNone(self.relay("status")["last_during_request"])

    def test_during_route_before_hook_no_duplicate_or_subagent_trigger(self):
        self.relay("config", "--continue-during", "project")
        self.send(prompt="修复")
        for _ in range(27):
            self.count(500)
        self.count(500, agent_id="child")
        self.assertEqual({}, self.send("PostToolUse"))
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200)
        self.log.write_text((json.dumps(row)+"\n")*28)
        self.assertIn("hookSpecificOutput", self.send("PostToolUse"))
        self.count(500)
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual(28, self.relay("status")["last_during_request"])

    def test_user_mode_never_opens_a_stop_pass(self):
        self.relay("config", "--continue-mode", "user", "--continue-on-stop", "once")
        self.send(prompt="请继续")
        self.count(300)
        self.assertEqual({}, self.send("Stop", last_assistant_message="已完成"))

    def test_desktop_project_automatic_dispatch_and_receipt(self):
        self.relay("config", "--continue-mode", "user", "--auto-handoff", "project")
        self.assertEqual("off", self.relay("status", cwd=self.home)["auto_handoff"])
        self.send(prompt="继续验证")
        self.count(h.TOKENS)
        alert = self.send("PostToolUse")
        self.assertIn("create_thread", str(alert))
        self.assertIn("dispatch", str(alert))
        self.assertEqual({}, self.send("PostToolUse"))
        self.assertEqual("offered", self.relay("status")["handoff_state"])
        note = self.data / self.session / (str(uuid4()) + ".md")
        body = "\n".join("- " + k + "　已核对" for k in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, self.session, note.stem, body)
        args = ("dispatch", "--file", str(note), "--sha256", saved["sha256"])
        self.relay(*args[:-1], "bad", ok=False)
        self.assertEqual("reserved", self.relay(*args)["handoff_state"])
        self.relay(*args, ok=False)
        target = str(uuid4())
        self.relay(*args, "--created", target)
        self.assertEqual(target, self.relay("status")["target_thread"])
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send(prompt="继续")))

    def test_dispatch_accepts_only_matching_early_claim_on_created(self):
        subprocess.run(["git", "init", "-q", str(self.cwd)], check=True)
        self.relay("config", "--auto-handoff", "project")
        self.send(prompt="继续核对交接")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        source, target = self.session, str(uuid4())
        note = self.data / source / (str(uuid4()) + ".md")
        body = "\n".join("- " + key + "　已核对" for key in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, source, note.stem, body)
        args = ("--file", str(note), "--sha256", saved["sha256"])
        self.assertEqual("reserved", self.relay("dispatch", *args)["handoff_state"])
        changed = self.cwd / "work.txt"
        changed.write_text("changed before claim", encoding="utf-8")
        self.relay("dispatch", *args, "--created", target, ok=False)
        changed.unlink()
        self.session = target
        self.relay("check", *args, "--claim")
        changed.write_text("target already working", encoding="utf-8")
        self.session = source
        self.relay("check", *args, ok=False)
        self.relay("dispatch", *args, "--created", str(uuid4()), ok=False)
        self.assertEqual("reserved", self.read_state()["handoff_state"])
        result = self.relay("dispatch", *args, "--created", target)
        self.assertEqual(("created", target), (result["handoff_state"], result["target_thread"]))
        self.relay("dispatch", *args, ok=False)
        self.relay("dispatch", *args, "--created", target, ok=False)

    def test_dispatch_rechecks_input_after_offer_without_duplicate_prompt(self):
        self.relay("config", "--auto-handoff", "project")
        self.send(prompt="继续处理")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        summary = self.home / "progress.md"
        body = "\n".join("- " + key + "　已核对" for key in h.FIELDS + h.CONTEXT_FIELDS)
        def prepare(text):
            summary.write_text(text, encoding="utf-8")
            saved = self.relay("save", "--require-context", "--summary", str(summary))
            return ("dispatch", "--file", saved["file"], "--sha256", saved["sha256"])
        old = prepare(body)
        result = self.send(prompt="补充验收条件")
        self.assertNotIn("create_thread", str(result))
        self.relay(*old, ok=False)
        self.assertEqual("offered", self.read_state()["handoff_state"])
        fresh = prepare(body.replace("已核对", "已核对补充要求"))
        self.assertEqual("reserved", self.relay(*fresh)["handoff_state"])

    def test_dispatch_refuses_changed_model_and_plan_after_offer(self):
        self.relay("config", "--auto-handoff", "project")
        self.send(prompt="核对执行进度")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        summary = self.home / "progress.md"
        summary.write_text("\n".join("- " + k + "　已核对" for k in h.FIELDS + h.CONTEXT_FIELDS),
                           encoding="utf-8")
        for change in (dict(model="pirten/other"), dict(permission_mode="plan")):
            self.send(prompt="调整范围", **change)
            saved = self.relay("save", "--require-context", "--summary", str(summary))
            self.relay("dispatch", "--file", saved["file"], "--sha256", saved["sha256"], ok=False)
        self.assertNotIn("reserved_note", self.read_state())

    def pending_dispatch(self):
        self.relay("config", "--auto-handoff", "project")
        self.send(prompt="核对当前进度和剩余验收")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        note = self.data / self.session / (str(uuid4()) + ".md")
        body = "\n".join("- " + k + "　已核对" for k in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, self.session, note.stem, body)
        return "--file", str(note), "--sha256", saved["sha256"]

    def test_pending_dispatch_requires_current_root_context(self):
        args = self.pending_dispatch()
        for name, changes in (("PostToolUse", dict(model="pirten/other")),
                              ("Stop", dict(permission_mode="plan")),
                              ("PostModelRequest", dict(model="pirten/other", request_id=str(uuid4())))):
            with self.subTest(event=name):
                self.send(name, **changes)
                self.send("PostToolUse", turn_id=str(uuid4()))
                self.assertIn("offer_context_changed", self.relay("status")["auto_blockers"])
                self.relay("dispatch", *args, ok=False)
                self.assertNotIn("reserved_note", self.read_state())
                self.assertNotIn("create_thread", str(self.send("PostToolUse")))
        self.count(100, agent_id=str(uuid4()), model="pirten/other")
        self.assertEqual("reserved", self.relay("dispatch", *args)["handoff_state"])

    def test_reserved_cancellation_keeps_acknowledgement_but_blocks_claim(self):
        args = self.pending_dispatch()
        self.relay("dispatch", *args)
        self.send(prompt=h.DISARM)
        status = self.relay("status")
        self.assertTrue(status["session_disabled"])
        self.assertEqual("reserved", status["handoff_state"])
        self.relay("dispatch", *args, ok=False)
        target = str(uuid4())
        self.assertEqual(target, self.relay("dispatch", *args, "--created", target)["target_thread"])
        self.send(prompt=h.DISARM)
        self.assertEqual("created", self.relay("status")["handoff_state"])
        self.session = target
        self.relay("check", *args, "--claim", ok=False)
        self.assertFalse(Path(args[1]).with_suffix(".claimed").exists())

    def test_offer_from_an_earlier_turn_cannot_be_dispatched(self):
        args = self.pending_dispatch()
        self.turn = str(uuid4())
        self.send(prompt="继续复核其余验收")
        self.assertIn("offer_turn_changed", self.relay("status")["auto_blockers"])
        self.relay("dispatch", *args, ok=False)

    def test_cancel_after_early_claim_allows_only_original_acknowledgement(self):
        args = self.pending_dispatch()
        source, target = self.session, str(uuid4())
        self.relay("dispatch", *args)
        self.session = target
        self.relay("check", *args, "--claim")
        self.session = source
        self.send(prompt=h.DISARM)
        self.assertEqual("pending_confirmation", self.relay("status")["takeover"])
        self.relay("dispatch", *args, "--created", str(uuid4()), ok=False)
        self.relay("dispatch", *args, "--created", target)
        status = self.relay("status")
        self.assertTrue(status["session_disabled"])
        self.assertEqual("claimed", status["takeover"])

    def test_reserved_input_change_and_wrong_target_never_take_receipt(self):
        args = self.pending_dispatch()
        source, target = self.session, str(uuid4())
        self.relay("dispatch", *args)
        self.relay("dispatch", *args, "--created", target)
        self.session = str(uuid4())
        self.relay("check", *args, "--claim", ok=False)
        self.session = source
        self.send(prompt="补充验收条件后再继续")
        self.session = target
        self.relay("check", *args, "--claim", ok=False)
        self.assertFalse(Path(args[1]).with_suffix(".claimed").exists())

    def test_new_turn_does_not_recommend_recovery_for_an_old_failure(self):
        self.send(prompt="验证原任务")
        self.count(1200, status="failed", error="503 timeout")
        self.assertIn("recovery_link", self.relay("status"))
        self.turn = str(uuid4())
        self.send(prompt="检查新的工作范围")
        status = self.relay("status")
        self.assertNotIn("failed_turn", status["auto_blockers"])
        self.assertNotIn("recovery_link", status)
        self.assertEqual("historical", status["failure_scope"])
        self.assertEqual("awaiting_success", status["last_failure"]["recovery"])

    def test_dispatch_rechecks_note_before_recording_created_thread(self):
        self.relay("config", "--auto-handoff", "project", "--continue-mode", "user")
        self.send(prompt="完成原任务")
        self.count(h.TOKENS)
        self.assertIn("dispatch", str(self.send("PostToolUse")))
        note = self.data / self.session / (str(uuid4()) + ".md")
        body = "\n".join("- " + key + "　已核对" for key in h.FIELDS + h.CONTEXT_FIELDS)
        saved = h.save(note, self.cwd, self.session, note.stem, body)
        args = ("dispatch", "--file", str(note), "--sha256", saved["sha256"])
        self.assertEqual("reserved", self.relay(*args)["handoff_state"])
        note.write_bytes(note.read_bytes() + b"tampered")
        self.relay(*args, "--created", str(uuid4()), ok=False)
        self.assertEqual("reserved", self.relay("status")["handoff_state"])

    def test_auto_stop_without_tool_and_session_cancel(self):
        self.relay("config", "--auto-handoff", "all")
        self.send(prompt="修复")
        self.count(h.TOKENS)
        self.assertEqual("block", self.send("Stop", last_assistant_message="仍待测试")["decision"])
        self.assertNotIn("decision", self.send("Stop", last_assistant_message="已结束"))
        self.turn = str(uuid4())
        self.send(prompt=h.DISARM)
        self.turn = str(uuid4())
        self.assertNotIn("create_thread", str(self.send(prompt="继续")))
        self.assertTrue(self.relay("status")["session_disabled"])

    def test_persistent_auto_respects_plan_and_subagent(self):
        self.relay("config", "--auto-handoff", "all")
        self.send(prompt="分析", permission_mode="plan")
        self.count(h.TOKENS)
        self.assertNotIn("create_thread", str(self.send("PostToolUse")))
        self.turn = str(uuid4())
        self.send("SubagentStart", agent_id=str(uuid4()))
        self.assertNotIn("create_thread", str(self.send(prompt="执行")))

    def test_http_success_headers_do_not_prove_clean_route(self):
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200, upstream_status=200)
        rows = [row, dict(row, err="unexpected EOF", usage_unknown=True), dict(row, stop="incomplete")]
        self.log.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        routes = h.usage_stats(self.log, self.session)
        self.assertEqual((3, 1, 2, 3), (routes.total, routes.successful, routes.errors, routes.upstream_200))
        self.assertEqual(200, routes.last_status)
        self.assertIs(routes.last_ok, False)
        self.assertFalse(routes.limited)
        self.assertNotIn("EOF", repr(routes))

    def test_unknown_usage_alone_is_not_a_failed_route(self):
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   session=self.session, status=200, stop="completed", usage_unknown=True)
        self.log.write_text(json.dumps(row), encoding="utf-8")
        routes = h.usage_stats(self.log, self.session)
        self.assertEqual(1, routes.successful)
        self.assertIs(routes.last_ok, True)

    def test_route_success_and_upstream_200_are_separate(self):
        row = dict(provider="pirten", host="free.pirten.com", ep="/v1/responses",
                   native_session=self.session, status=200, upstream_status=200)
        rows = [row, dict(row, status=499), dict(row, status=400, upstream_status=400)]
        self.log.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        routes = h.usage_stats(self.log, self.session)
        self.assertEqual((3, 1, 2, 2), (routes.total, routes.successful, routes.errors, routes.upstream_200))
        self.assertFalse(routes.limited)

    def test_explicit_limit_on_failed_attempt_before_another_prompt(self):
        self.send(prompt="工作")
        failure = dict(status="failed", error="本会话累计调用已达 100 次上限，请新开会话继续")
        msg = self.count(0, **failure)["systemMessage"]
        self.assertIn("codex://threads/new?", msg)
        self.assertIn(self.session, msg)
        self.assertTrue(self.read_state()["hard_stop"])
        self.assertNotIn("create_thread", str(self.send("Stop")))
        self.assertNotIn("decision", self.send("Stop"))

    def test_stop_pass_requires_explicit_switch_and_can_never_loop(self):
        self.relay("config", "--continue-mode", "normal", "--continue-on-stop", "once")
        self.send(prompt="请继续")
        self.count(100)
        stop = dict(last_assistant_message="完成这一阶段")
        result = self.send("Stop", **stop)
        self.assertEqual("block", result["decision"])
        self.assertIn("自动", result["reason"])
        self.assertNotIn("decision", self.send("Stop", **stop))
        for params in (dict(stop_hook_active=True), dict(permission_mode="plan"),
                       dict(last_assistant_message="")):
            self.turn = str(uuid4())
            self.send(prompt="请继续")
            self.assertNotIn("decision", self.send("Stop", **{**stop, **params}))
        self.turn = str(uuid4())
        self.send(prompt="仅解释当前状态")
        self.assertNotIn("decision", self.send("Stop", **stop))
        self.turn = str(uuid4())
        self.send(prompt="请继续")
        self.count(0, status="failed", error="timeout")
        self.assertNotIn("decision", self.send("Stop", **stop))
        self.turn = str(uuid4())
        self.send(prompt="请继续")
        self.count(h.TOKENS)
        self.assertNotIn("decision", self.send("Stop", **stop))

    def test_hard_limit_produces_thread_recovery_link_and_error_breakdown(self):
        rows = []
        for index in range(100):
            rows.append(dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses",
                             session=self.session, status=400 if index == 99 else 200,
                             upstream_status=400 if index == 99 else 200))
        self.log.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        result = self.send(prompt="请继续")
        self.assertIn("错误 1 次", result["systemMessage"])
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("旧会话出现供应商拒绝", context)
        link = re.search(r"codex://[^)]+", context).group(0)
        self.assertIn(self.session, parse_qs(urlparse(link).query)["prompt"][0])


if __name__ == "__main__":
    unittest.main()
