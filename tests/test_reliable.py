"""0.6 migration, lifecycle, ordinary work and retry boundary regressions."""
import importlib.util
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_handoff as fixture
import relay
import mission
from runtime import observe

root = fixture.path.parents[3]
version = json.loads((fixture.path.parents[1] / ".codex-plugin/plugin.json").read_bytes())["version"]
major, minor, patch_level = map(int, version.split("."))
newer = f"{major}.{minor}.{patch_level + 1}"
spec = importlib.util.spec_from_file_location("upgrade", root/"scripts/upgrade.py")
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class Reliable(unittest.TestCase):
    def setUp(self):
        self.f = fixture.Hooks()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.relay("config", "--continue-mode", "both", "--continue-on-stop", "bounded",
                     "--continue-during", "all", "--auto-handoff", "all")
        self.script = fixture.path.parents[1]/"skills/pirten-handoff/scripts/mission.py"

    def task(self, *args, ok=True):
        f = self.f
        cmd = [sys.executable, "-X", "utf8", "-I", "-B", str(self.script), *args,
               "--project",str(f.cwd),"--id","work-"+f.turn,"--session",f.session]
        res = subprocess.run(cmd, env=dict(os.environ,CODEX_HOME=str(f.home),CODEX_THREAD_ID=f.session),
                             cwd=f.cwd, capture_output=True, timeout=10)
        self.assertEqual(int(not ok), res.returncode, res.stderr.decode())
        return json.loads(res.stdout if ok else res.stderr)

    def test_outage_incomplete_failures_and_structured_quota_never_unlock_stop(self):
        for status, error, reason in [
                ("incomplete", None, "unknown"), ("success", "unexpected EOF", "transient"),
                ("failed", {"message":"connection was forcibly closed by the remote host"}, "transient"),
                ("error", {"code":"insufficient_quota", "message":"PRIVATE"}, "quota"),
                ("completed", {"code":"unauthorized", "message":"EOF"}, "permanent"),
                ("response.failed", {"message":"unexpected EOF"}, "transient")]:
            with self.subTest(status=status, reason=reason):
                state = dict(n=1)
                observe(state, dict(turn_id="t", model="m", request_id="r", status=status, error=error))
                self.assertEqual("t", state.get("failed_turn"))
                self.assertEqual(reason, state["last_failure"]["reason"])
                self.assertNotIn("PRIVATE", str(state))
        f = self.f
        f.send(prompt="继续")
        result = f.count(100, status="failed", error={"code":"insufficient_quota", "message":"PRIVATE"})
        self.assertTrue(f.read_state()["hard_stop"])
        self.assertIn("上限", result["systemMessage"])
        self.assertNotIn("PRIVATE", str(result))

    def test_outage_late_lower_attempt_and_old_tool_cannot_disturb_the_new_turn(self):
        f = self.f
        f.send(prompt="继续")
        old = f.turn
        f.turn = str(uuid4())
        f.send(prompt="继续")
        key = str(uuid4())
        f.count(180000, key, 3, status="completed")
        f.count(0, key, 2, status="failed", error="unexpected EOF")
        f.count(5, turn_id=old, status="failed", error="unexpected EOF")
        self.assertEqual({}, f.send("PostToolUse", turn_id=old))
        self.assertEqual({}, f.send("Stop", turn_id=old, last_assistant_message="仍有工作"))
        state = f.read_state()
        self.assertEqual(180000, state["tokens"])
        self.assertNotIn("failed_turn", state)
        self.assertNotIn("asked", state)
        self.assertEqual(3, state["n"])
        self.assertIn("create_thread", str(f.send("PostToolUse")))

    def test_outage_route_only_failure_delays_offer_and_stop_without_spending_credit(self):
        f = self.f
        f.send(prompt="请继续")
        row = dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses", model="test",
                   native_session=f.session, status=200, upstream_status=200)
        f.log.write_text(json.dumps(dict(row, err="unexpected EOF PRIVATE")), encoding="utf8")
        f.count(120, status="completed")
        self.assertNotIn("decision", f.send("Stop", last_assistant_message="仍有检查工作"))
        f.count(180000, status="completed")
        for other in (dict(model="other"), dict(provider="pirten"), dict(kind="subagent"),
                      dict(native_session=str(uuid4()), session=f.session), dict(stop="incomplete")):
            with f.log.open("a", encoding="utf8") as stream:
                stream.write("\n" + json.dumps(dict(row, **other)))
            self.assertNotIn("create_thread", str(f.send("PostToolUse")))
            self.assertNotIn("asked", f.read_state())
        self.assertNotIn("last_failure", f.read_state())
        with f.log.open("a", encoding="utf8") as stream:
            stream.write("\n" + json.dumps(dict(row, stop="completed")))
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        self.assertEqual({}, f.send("PostToolUse"))

    def test_outage_dispatch_rechecks_log_without_replaying_an_uncertain_send(self):
        f = self.f
        f.send(prompt="请核验编排进度和剩余工作")
        f.count(180000, status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        note = f.home / "progress.md"
        note.write_text("\n".join("- "+k+"　按实际进度核对" for k in fixture.h.FIELDS + fixture.h.CONTEXT_FIELDS),
                        encoding="utf8")
        saved = f.relay("save", "--summary", str(note), "--require-context")
        args = ("--file", saved["file"], "--sha256", saved["sha256"])
        log = f.home / ".config/magpie/usage.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        row = dict(provider="pirten-fix", host="api.pirten.com", ep="/v1/responses",
                   session=f.session, model="test", status=200, upstream_status=200)
        bad = json.dumps(dict(row, err="unexpected EOF PRIVATE"))
        log.write_text(bad, encoding="utf8")
        f.relay("dispatch", *args, ok=False)
        status = f.relay("doctor")
        self.assertIn("route_incomplete", status["auto_blockers"])
        self.assertIn("recovery_link", status)
        self.assertEqual("offered", status["handoff_state"])
        self.assertNotIn("PRIVATE", str(status))
        log.write_text(bad+"\n"+json.dumps(row), encoding="utf8")
        self.assertEqual("reserved", f.relay("dispatch", *args)["handoff_state"])
        with log.open("a", encoding="utf8") as stream:
            stream.write("\n" + bad)
        f.relay("dispatch", *args, ok=False)
        target = str(uuid4())
        self.assertEqual(target, f.relay("dispatch", *args, "--created", target)["target_thread"])

    def test_retry_recovers_once_then_handoff(self):
        f = self.f
        f.send(prompt="请继续")
        key = str(uuid4())
        f.count(180000,key,status="failed",error="unexpected EOF")
        self.assertNotIn("create_thread", str(f.send("PostToolUse")))
        self.assertNotIn("asked", f.read_state())
        f.count(180000,key,status="completed")
        self.assertEqual("awaiting_success", f.read_state()["last_failure"]["recovery"])
        f.count(180000,key,2,status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        self.assertEqual({}, f.send("PostToolUse"))
        result = f.relay("status")
        self.assertEqual("higher_attempt",result["last_failure"]["evidence"])
        self.assertEqual(2, result["identified_hook_requests"])
        self.assertNotIn("unexpected EOF", str(result))

    def test_new_request_recovers_stop_only_for_same_model_and_turn(self):
        f = self.f
        f.send(prompt="请继续")
        f.count(0,status="failed",error={"message":"timeout"})
        for kw in (dict(model="pirten/other"),dict(kind="compaction"),dict(turn_id=str(uuid4())),
                   dict(permission_mode="plan"), dict(agent_id=str(uuid4()))):
            f.send("PostModelRequest",request_id=str(uuid4()), status="success",**kw)
            self.assertEqual(f.turn,f.read_state()["failed_turn"])
        f.count(100,status="succeeded")
        self.assertEqual("block",f.send("Stop",last_assistant_message="还需核对")["decision"])
        self.assertEqual("new_successful_request", f.relay("status")["last_failure"]["evidence"])

    def test_unrecoverable_and_user_pause(self):
        for status,error,reason in (("cancelled","timeout","cancelled"),("failed","cancelled by user","cancelled"),
                ("failed","502 certificate validation failed","permanent"),("failed","unexpected","unknown"),
                ("failed","insufficient_quota","quota")):
            s = dict(n=1)
            ev = dict(turn_id="t",model="m",request_id="r",status=status,error=error)
            observe(s,ev)
            observe(s,dict(ev,status="completed",attempt_number=2,error=None))
            self.assertEqual(("t",reason), (s["failed_turn"],s["last_failure"]["reason"]))
        f = self.f
        f.send(prompt="请继续")
        f.count(0,status="failed",error="timeout")
        f.send(prompt="先暂停")
        f.count(180000,status="completed")
        self.assertNotIn("create_thread",str(f.send("PostToolUse")))
        self.assertNotIn("decision",f.send("Stop",last_assistant_message="仍待检查"))

    def test_recovery_budget_and_no_reset_on_success(self):
        f = self.f
        f.send(prompt="修复并测试")
        for i in range(4):
            f.count(100,status="failed",error="HTTP 503")
            f.count(100,status="completed")
        self.assertEqual("retry_budget",f.relay("status")["last_failure"]["reason"])
        self.assertEqual(f.turn,f.read_state()["failed_turn"])
        self.assertNotIn("decision",f.send("Stop",last_assistant_message="仍需检查"))

    def test_no_recovery_of_legacy_or_unmatched_event(self):
        s = dict(failed_turn="x",n=2)
        observe(s,dict(turn_id="x",model="m",status="failed",error="timeout"))
        observe(s,dict(turn_id="x",model="m",request_id="id",status="completed"))
        self.assertEqual("legacy_unknown",s["last_failure"]["reason"])
        self.assertEqual("x",s["failed_turn"])

    def test_persistent_retry_budget_requires_success_then_matching_progress(self):
        f = self.f
        f.send(prompt="修复并回归")
        for n in range(4):
            f.count(100, status="failed", error="502 EOF")
            if n < 3:
                f.count(100, status="completed")
        f.send("PostToolUse")
        self.assertEqual(f.turn, f.read_state()["failed_turn"])
        f.count(100, status="completed")
        for changed in (dict(turn_id=str(uuid4())), dict(model="pirten/other"),
                        dict(permission_mode="plan"), dict(agent_id=str(uuid4()))):
            f.send("PostToolUse", **changed)
            self.assertEqual(f.turn, f.read_state()["failed_turn"])
        f.count(180000, status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        self.assertEqual({}, f.send("PostToolUse"))
        state = f.read_state()
        self.assertNotIn("failed_turn", state)
        self.assertEqual(4, state["last_failure"]["transients"])
        self.assertEqual("success_then_tool", state["last_failure"]["evidence"])
        self.assertEqual("offered", state["handoff_state"])

    def test_stop_offer_recovery_does_not_repeat_or_override_a_revocation(self):
        f = self.f
        f.send(prompt="核实已有任务和进展")
        f.count(180000, status="completed")
        offer = f.send("Stop", last_assistant_message="已核实，仍有下一步")
        self.assertIn("create_thread", offer["reason"])
        for revoked in (False, True):
            for _ in range(4):
                f.count(180000, status="failed", error="503 timeout")
            f.count(180000, status="completed")
            if revoked:
                f.send(prompt=fixture.h.DISARM)
            self.assertEqual({}, f.send("PostToolUse"))
            state = f.read_state()
            if revoked:
                self.assertEqual(f.turn, state["failed_turn"])
                self.assertEqual("cancelled", state["handoff_state"])
            else:
                self.assertNotIn("failed_turn", state)
                self.assertEqual("offered_stop", state["handoff_state"])

    def test_delegated_offer_rechecks_receipt_after_transient_failures(self):
        f = self.f
        receipt = f.claimed_delegation().with_suffix(".claimed")
        f.count(180000, status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        for _ in range(4):
            f.count(180000, status="failed", error="connection reset")
        f.count(180000, status="completed")
        receipt.write_text(str(uuid4()), encoding="ascii")
        self.assertEqual({}, f.send("PostToolUse"))
        self.assertEqual(f.turn, f.read_state()["failed_turn"])
        receipt.write_text(f.session, encoding="ascii")
        self.assertEqual({}, f.send("PostToolUse"))
        self.assertNotIn("failed_turn", f.read_state())
        self.assertNotIn("user_turn", f.read_state())

    def test_excess_transients_never_clear_a_later_hard_failure_or_pause(self):
        for error in ("certificate validation failed", "cancelled by user", "unknown", "insufficient_quota", None):
            f = fixture.Hooks()
            f.setUp()
            try:
                f.relay("config", "--auto-handoff", "all")
                f.send(prompt="核对实际进展")
                for _ in range(4):
                    f.count(100, status="failed", error="503 timeout")
                f.count(100, status="completed")
                if error:
                    f.count(100, status="failed", error=error)
                else:
                    f.send(prompt="先暂停")
                f.count(180000, status="completed")
                self.assertNotIn("create_thread", str(f.send("PostToolUse")))
                self.assertEqual(f.turn, f.read_state()["failed_turn"])
            finally:
                f.doCleanups()

    def test_ordinary_work_no_implicit_authority_or_fake_milestones(self):
        f = self.f
        prompt = "请实现新功能并执行回归测试"
        result = f.send(prompt=prompt)
        self.assertIn("mission.py begin",str(result))
        self.assertNotIn(prompt,str(f.read_state()))
        f.count(100)
        self.assertNotIn("decision", f.send("Stop",last_assistant_message="仍需验证"))
        f.send("PostToolUse")
        for message in ("已完成全部", "需要用户确认", "权限不足", "交付检查通过", "没有进展"):
            self.assertNotIn("decision", f.send("Stop",last_assistant_message=message))
        self.assertEqual("block",f.send("Stop",last_assistant_message="仍需验收")["decision"])
        f.count(100)
        f.send("PostToolUse")
        self.assertNotIn("decision", f.send("Stop",stop_hook_active=True,last_assistant_message="仍需验收"))
        self.assertEqual("no_progress",f.read_state()["stop_reason"])

    def test_ordinary_atomic_begin_follow_and_duplicate(self):
        f = self.f
        f.send(prompt="请修复并验收")
        f.count(100)
        args = ("begin","--objective","验收","--requirements","修复后验收")
        self.task(*args,"--max-sessions","1",ok=False)
        start = self.task(*args)
        self.assertEqual("linked",start["follow"])
        self.assertEqual(["in_progress","pending"],[t["status"] for t in start["mission"]["tasks"]])
        self.task(*args,ok=False)
        self.task("checkpoint","--task","work","--next-step","verify",
                  "--evidence",'[{"kind":"test","value":"local fixture","status":"passed"}]')
        self.assertEqual("block",f.send("Stop",last_assistant_message="下一步核对")["decision"])
        result = f.relay("status")
        self.assertEqual(2,len(result["mission_detail"]["unfinished"]))
        self.assertEqual(2,result["stop_remaining"])
        self.assertEqual(version,result["runtime_version"])
        self.assertEqual(1,result["user_submissions"])

    def test_legacy_stop_typo_requires_exact_user_marker_and_completed_source(self):
        f = self.f
        f.send(prompt="修复交接")
        self.task("begin", "--objective", "验收", "--requirements", "验证交接")
        marker = self.task("handoff", "--task", "work")["marker"]
        wrong = marker.replace(f.turn, str(uuid4()))
        note = f.data / f.session / (f.turn + ".md")
        with patch.dict(os.environ, CODEX_HOME=str(f.home)):
            saved = relay.save(note, f.cwd, f.session, f.turn, (
                f"- 目标与验收　验证交接\n- 已做改动　work-{f.turn}\n- 验证结果　已核实\n"
                f"- 下一步　{wrong} 继续审查\n- 约束与风险　只读\n"))
        owner, f.session, turn = f.session, str(uuid4()), str(uuid4())
        with closing(sqlite3.connect(f.home / "thread_history_1.sqlite")) as db:
            db.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)")
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,item_type,item_json,rollout_ordinal)")
            db.executemany("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", [(owner,f.turn),(f.session,turn)])
            def submit(text):
                payload = json.dumps(dict(content=[dict(type="text", text=text)]))
                db.execute("INSERT INTO thread_items VALUES(?,?,?, 'userMessage',?, "
                           "(SELECT count(*)+2 FROM thread_items))", (f.session,turn,str(uuid4()),payload))
                db.commit()
            submit(f"{note} {marker}")
            args = ("resume", "--task", "work", "--file", str(note), "--sha256", saved["sha256"])
            checked = (*args, "--reviewed-marker", marker)
            self.task(*checked, ok=False)
            f.relay("check", "--file", str(note), "--claim")
            self.task(*checked, ok=False)
            db.execute("UPDATE thread_turns SET status='completed' WHERE thread_id=?", (owner,))
            for bad in (str(note), marker, f"{note} {wrong}", f"{note} {marker} {wrong}"):
                submit(bad)
                self.task(*checked, ok=False)
            submit(f"{note} {marker}")
            self.task(*args, ok=False)
            self.task(*args, "--reviewed-marker", wrong, ok=False)
            resumed = self.task(*checked)
            self.assertEqual((2, 1), (resumed["session_count"], resumed["task"]["attempts"]))
            self.assertEqual(saved["sha256"], relay.digest(note.read_bytes()))
            self.task(*checked, ok=False)

    def test_ordinary_questions_plan_and_pause(self):
        for prompt in ("请问如何修复", "只分析升级影响","停止开发","怎么测试？"):
            self.f.turn = str(uuid4())
            self.assertNotIn("mission.py begin",str(self.f.send(prompt=prompt)))
        self.assertNotIn("mission.py begin",str(self.f.send(prompt="执行修复",permission_mode="plan")))

    def test_native_schedule_28_48_68_78_and_status(self):
        f = self.f
        f.relay("config","--during-requests","28","48","68")
        f.send(prompt="实现并验证")
        for i in range(1,79):
            f.count(800)
            out = f.send("PostToolUse")
            if i in (28,48,68):
                self.assertIn(str(i),out["systemMessage"])
            elif i == 78:
                self.assertIn("create_thread",str(out))
            else:
                self.assertEqual({},out)
        status = f.relay("status")
        self.assertEqual([28,48,68],status["during_sent"])
        self.assertEqual(3,status["during_count"])
        self.assertIsNone(status["next_during_request"])
        self.assertEqual(78,status["hooks"]["PostModelRequest"]["runs"])
        self.assertIn("offered",status["auto_blockers"])

    def delegated_schedule(self):
        f = self.f
        f.claimed_delegation()
        f.relay("config", "--continue-mode", "both", "--continue-on-stop", "bounded",
                "--during-requests", "28", "48", "68")
        return f

    def test_delegation_route_only_errors_keep_exact_thresholds(self):
        f = self.delegated_schedule()
        row = dict(provider="pirten-fix", host="free.pirten.com", ep="/v1/responses",
                   native_session=f.session, status=200)
        with f.log.open("w", encoding="utf8") as log:
            for n in range(1, 79):
                failed = n in (2, 3)
                log.write(json.dumps(dict(row, status=502, err="EOF") if failed else row) + "\n")
                log.flush()
                if failed:
                    continue  # No failure event was emitted by the host.
                f.count(1000, status="completed")
                result = f.send("PostToolUse")
                if n in (28, 48, 68):
                    self.assertIn(str(n), result["systemMessage"])
                    self.assertEqual({}, f.send("PostToolUse"))
                elif n == 78:
                    self.assertIn("create_thread", str(result))
                else:
                    self.assertEqual({}, result)
        state = f.read_state()
        self.assertEqual((78, 76, 2), (state["n"], state["successful"], state["errors"]))
        self.assertEqual([28, 48, 68], state["during_sent"])
        self.assertNotIn("last_failure", state)
        self.assertNotIn("user_turn", state)

    def late_model_results(self):
        f = self.delegated_schedule()
        # Tool #78 finishes before its model result. The final reply has no tool call.
        for n in range(1, 78):
            f.count(1000)
            if n in (28, 48, 68):
                self.assertIn(str(n), f.send("PostToolUse")["systemMessage"])
        self.assertEqual({}, f.send("PostToolUse"))
        f.count(1000)
        f.count(1000)
        return f

    def test_late_model_after_fast_tool_stops_when_finished(self):
        f = self.late_model_results()
        self.assertNotIn("decision", f.send("Stop", last_assistant_message="已完成"))
        self.assertNotIn("auto_offered", f.read_state())

    def test_late_model_after_fast_tool_offers_once_when_unfinished(self):
        f = self.late_model_results()
        reply = dict(last_assistant_message="尚有工作，待继续验证")
        self.assertEqual("block", f.send("Stop", **reply)["decision"])
        self.assertEqual("offered_stop", f.read_state()["handoff_state"])
        self.assertNotIn("decision", f.send("Stop", stop_hook_active=True, **reply))
        self.assertNotIn("user_turn", f.read_state())

    def test_state_junction_is_checked_after_resolution(self):
        private = self.f.home/"external"/"magpie-handoff"
        private.mkdir(parents=True)
        shared = self.f.cwd/"shared"
        shared.mkdir()
        alias = shared/"magpie-handoff"
        if os.name=="nt":
            subprocess.run(["powershell","-NoProfile","-Command",
                            "New-Item -ItemType Junction -Path $env:TEST_ALIAS -Target $env:TEST_PRIVATE"],
                           env=dict(os.environ,TEST_ALIAS=str(alias),TEST_PRIVATE=str(private)),
                           capture_output=True,check=True)
        else:
            alias.symlink_to(private,target_is_directory=True)
        with patch.dict(os.environ,AGENT_SKILL_STATE_DIR=str(shared)):
            self.assertEqual(private,relay.ensure_external_state(self.f.home,self.f.cwd))
            self.assertTrue(mission._mission_dir(self.f.cwd).is_relative_to(private))
            for fn in (lambda:relay.ensure_external_state(self.f.home,private),lambda:mission._mission_dir(private)):
                with self.assertRaises(ValueError):fn()

    def test_immutable_upgrade_preserves_legacy_and_denies_same_version_drift(self):
        cache = self.f.home/"plugins/cache/handoff-local/pirten-handoff"
        old = cache/"0.5.0"
        old.mkdir(parents=True)
        (old/"original").write_bytes(b"old")
        source = fixture.path.parents[1]
        self.assertEqual("preview",upgrade.stage(source,self.f.home)["status"])
        result = upgrade.stage(source,self.f.home,True)
        self.assertEqual("staged_review_required",result["status"])
        self.assertEqual("unchanged",upgrade.stage(source,self.f.home,True)["status"])
        target = Path(result["path"])/"hooks/handoff.py"
        target.write_bytes(b"different")
        with self.assertRaises(ValueError):upgrade.stage(source,self.f.home,True)
        self.assertEqual(b"different",target.read_bytes())
        self.assertEqual(b"old",(old/"original").read_bytes())

    def test_legacy_missing_events_offer_once_without_fake_user_or_counts(self):
        from argparse import Namespace
        f = self.f
        f.transcript = f.home/"sessions"/(f.session+".jsonl")
        f.write_meta()
        self.task("begin","--objective","本地核验","--requirements","测试恢复")
        self.task("checkpoint","--task","work","--next-step","verify",
                  "--evidence",'[{"kind":"test","value":"fixture","status":"passed"}]')
        item = dict(type="UserMessage",content=[dict(type="text",text="测试并修复")])
        with closing(sqlite3.connect(f.home/"thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_type,item_json)")
            db.execute("INSERT INTO thread_items VALUES(?,?,?,?)",(f.session,f.turn,"userMessage",json.dumps(item)))
        start = dict(type="task_started",turn_id=f.turn,root_turn_id=f.turn,
                     turn_attribution=dict(turn_trigger="composer"),collaboration_mode_kind="default")
        ctx = dict(model="pirten/test",cwd=str(f.cwd),turn_id=f.turn,disabled_plugin_ids=[])
        with f.transcript.open("a",encoding="utf8") as out:
            for typ, data in [("event_msg",start),("turn_context",ctx),
                              ("event_msg",dict(type="item_completed",item=item)),
                              ("event_msg",dict(type="token_count",info=dict(last_token_usage=dict(input_tokens=100))))]:
                out.write("\n"+json.dumps(dict(type=typ,payload=data)))
        args = Namespace(transcript=f.transcript,host="desktop",id="work-"+f.turn,repo=".",offer=True)
        diag = relay.diagnostic_module()
        test_hooks = {k:dict(enabled=True,trust="trusted",version=version,script_exists=True) for k in diag.EVENTS}
        folder = f.data/f.session
        with patch.object(Path,"cwd",return_value=f.cwd),patch.object(relay,"diagnostic_module",return_value=diag), \
                patch.object(relay,"pirten_route",return_value=True), \
                patch.object(diag,"inspect_host",return_value=(test_hooks,0)),patch.object(relay,"usage_stats") as routes:
            routes.return_value = relay.Routes(77,77,0,False,200,77)
            with self.assertRaisesRegex(ValueError,"提前"):relay.recover(f.home,folder,args)
            routes.return_value = relay.Routes(78,78,0,False,200,78)
            test_hooks["Stop"]["trust"] = "untrusted"
            with self.assertRaisesRegex(ValueError,"审阅"):relay.recover(f.home,folder,args)
            test_hooks["Stop"]["trust"] = "trusted"
            self.assertFalse((folder/"counts.db").exists())
            self.assertEqual("offered",relay.recover(f.home,folder,args)["handoff_state"])
            with self.assertRaises(ValueError):relay.recover(f.home,folder,args)
            self.assertNotIn("user_turn",f.read_state())
            self.assertIsNone(f.relay("status")["user_submissions"])
            with f.transcript.open("a",encoding="utf8") as out:
                out.write("\n"+json.dumps(dict(type="event_msg",payload=dict(type="turn_aborted"))))
            with self.assertRaises(ValueError):relay.live_composer(f.home,f.session,f.transcript,f.cwd)

    def test_pirten_api_requires_unique_enabled_alias_and_exact_endpoint(self):
        f = self.f
        for alias in ("pirten", "pirten-fix"):
            model = alias + "/test"
            for suffix in ("", "/"):
                item = dict(id=alias, responses="https://api.pirten.com/v1" + suffix)
                f.providers.write_text(json.dumps(dict(providers=[item])))
                self.assertTrue(relay.pirten_route(f.log, model))
                for bad in ([item, item], [dict(item, off=True)], [dict(item, id="other")]):
                    f.providers.write_text(json.dumps(dict(providers=bad)))
                    self.assertFalse(relay.pirten_route(f.log, model))
            for url in ("pirten", "api.pirten.com", "https://api.pirten.com", "http://api.pirten.com/v1",
                        "https://api.pirten.com/v2", "https://api.pirten.com/v1?x", "https://api.pirten.com/v1//",
                        "https://api.pirten.com.invalid/v1", "https://api.pirten.com@other.invalid/v1",
                        "https://free.pirten.com/v1"):
                f.providers.write_text(json.dumps(dict(providers=[dict(id=alias, responses=url)])))
                self.assertFalse(relay.pirten_route(f.log, model), url)

    def test_route_guard_for_all_events_and_provider_switch(self):
        f = self.f
        for event in relay.diagnostic_module().EVENTS:
            for model in ("other/x", "pirten-shadow/x", "gpt-5"):
                self.assertEqual({}, f.send(event, model=model, prompt="修复并验证"))
            self.assertEqual({}, f.send(event, model_provider="other", prompt="修复并验证"))
        self.assertFalse(f.data.exists())
        f.send(prompt="修复并验证")
        f.count(10)
        before = f.read_state()
        for route in ("https://other.invalid/v1", "https://free.pirten.com.invalid/v1", None):
            f.providers.write_text(json.dumps(dict(providers=[dict(id="pirten-fix", responses=route)])))
            for event in relay.diagnostic_module().EVENTS:
                self.assertEqual({}, f.send(event, prompt="请继续"))
        f.providers.unlink()
        self.assertEqual({}, f.count(400000))
        self.assertEqual(before, f.read_state())

    def test_latest_turn_blocks_upgrade_except_current_maintenance(self):
        f = self.f
        (f.home/"plugins/cache/handoff-local/pirten-handoff/0.6.2").mkdir(parents=True)
        index, turns = sqlite3.connect(f.home/"state_5.sqlite"), sqlite3.connect(f.home/"thread_history_1.sqlite")
        self.addCleanup(index.close)
        self.addCleanup(turns.close)
        index.execute("CREATE TABLE threads(id,originator,source,model_provider,model)")
        turns.execute("CREATE TABLE thread_turns(thread_id,status,rollout_ordinal)")
        for key, model in ((f.session, "pirten/test"), ("other", "else/test"), ("stale", "pirten-fix/test")):
            index.execute("INSERT INTO threads VALUES(?,'Codex Desktop','vscode','magpie',?)", (key, model))
            turns.execute("INSERT INTO thread_turns VALUES(?,'inProgress',1)", (key,))
        turns.execute("INSERT INTO thread_turns VALUES('stale','failed',2)")
        index.commit()
        turns.commit()
        src = fixture.path.parents[1]
        self.assertEqual([f.session], upgrade.stage(src, f.home)["active_sessions"])
        with self.assertRaisesRegex(ValueError, "活动"):
            upgrade.stage(src, f.home, True)
        with patch.dict(os.environ, CODEX_THREAD_ID=f.session):
            with self.assertRaisesRegex(ValueError, "当前维护"):
                upgrade.stage(src, f.home, True, "another")
            self.assertEqual("staged_review_required", upgrade.stage(src, f.home, True, f.session)["status"])

    def test_doctor_comparison_and_relink_without_credit(self):
        f = self.f
        f.send(prompt="开发并测试")
        f.count(10)
        self.task("begin","--objective","本地核验","--requirements","核对恢复")
        baseline = f.home/"baseline.json"
        baseline.write_text(json.dumps(f.relay("doctor")))
        hook = f.read_state()
        hook.pop("follow")
        with closing(sqlite3.connect(f.data/f.session/"counts.db")) as db, db:
            db.execute("UPDATE state SET data=? WHERE id=1", (json.dumps(hook),))
        with closing(sqlite3.connect(f.home/"thread_history_1.sqlite")) as history, history:
            history.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)")
            history.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)",(f.session,f.turn))
        diag = f.relay("doctor","--baseline",str(baseline),"--expect-mission","work-"+f.turn)
        self.assertIn("mission_link_missing",diag["health"]["issues"])
        sample = json.loads(baseline.read_bytes())
        diag.update(route_requests=3)
        relay.diagnostic_module().doctor(diag, f.data/f.session, baseline)
        self.assertIn("model_hook_stalled",diag["health"]["issues"])
        sample["health"]["sample"]["thread"] = "other"
        baseline.write_text(json.dumps(sample))
        f.relay("doctor","--baseline",str(baseline),ok=False)
        route = f.home/".config/magpie/providers.json"
        route.parent.mkdir(parents=True)
        route.write_bytes(f.providers.read_bytes())
        with patch.dict(os.environ, HOME=str(f.home), USERPROFILE=str(f.home)):
            self.task("relink","--task","work","--turn",str(uuid4()),ok=False)
            self.assertEqual("linked", self.task("relink","--task","work","--turn",f.turn)["follow"])
            self.task("relink","--task","work","--turn",f.turn,ok=False)
        after = f.read_state()
        self.assertEqual("work-"+f.turn,after.pop("follow")["id"])
        self.assertEqual(hook,after)

    def test_stalled_first_turn_preserves_counts_and_never_replays_submit(self):
        from argparse import Namespace
        f = self.f
        f.send(prompt="开发并测试")
        f.count(10)
        self.task("begin","--objective","本地核验","--requirements","核对恢复")
        self.task("checkpoint","--task","work","--next-step","核实",
                  "--evidence",'[{"kind":"test","value":"fixture","status":"passed"}]')
        diag = relay.diagnostic_module()
        hooks = {k:dict(enabled=True,trust="trusted",version=version,script_exists=True) for k in diag.EVENTS}
        args = Namespace(transcript=f.transcript,host="desktop",id="work-"+f.turn,repo=".",offer=True)
        failure = dict(last_hook_failure_utc="2099-01-01",hook_failure_counts={"PostModelRequest":1})
        with patch.object(Path,"cwd",return_value=f.cwd), patch.object(relay,"diagnostic_module",return_value=diag), \
                patch.object(diag,"inspect_host",return_value=(hooks,0)), patch.object(relay,"usage_stats") as routes, \
                patch.object(relay,"live_composer",return_value=(f.turn,"pirten-fix/test",100)), \
                patch.object(relay,"pirten_route",return_value=True), patch.object(relay,"hook_failures") as failed:
            routes.return_value = relay.Routes(78,78,0,False,200,78)
            failed.return_value = {}
            with self.assertRaises(ValueError):
                relay.recover(f.home,f.data/f.session,args)
            failed.return_value = failure
            routes.return_value = relay.Routes(78,77,1,False,200,78,False)
            with self.assertRaisesRegex(ValueError, "未核实的失败"):
                relay.recover(f.home,f.data/f.session,args)
            routes.return_value = relay.Routes(78,78,0,False,200,78,True)
            self.assertEqual("offered",relay.recover(f.home,f.data/f.session,args)["handoff_state"])
            with self.assertRaises(ValueError):
                relay.recover(f.home,f.data/f.session,args)
        self.assertEqual(1,f.read_state()["n"])
        self.assertEqual(1,f.relay("status")["user_submissions"])

    def test_cross_turn_requires_matching_submit_tool_model_and_fresh_host(self):
        f = self.f
        f.send(prompt="修复并核实")
        f.count(100)
        f.send("PostToolUse")
        baseline = f.home / "start.json"
        sample = f.relay("doctor")
        sample["logged_hook_failures"] = 0
        sample["health"]["sample"]["failures"] = 0
        baseline.write_text(json.dumps(sample))
        module = relay.diagnostic_module()

        def check(ready=True, failures=0):
            data = f.relay("doctor")
            data.update(installed_version=version, host_ready=ready, lifecycle="current",
                        logged_hook_failures=failures, last_hook_failure_utc="2099-01-01T00:00:00+00:00")
            module.doctor(data, f.data/f.session, baseline)
            return data["health"]["cross_turn"]["status"]

        f.count(120)
        self.assertEqual("awaiting_next_turn", check())
        f.turn = str(uuid4())
        f.send(prompt="继续核对")
        f.count(160)
        self.assertEqual("incomplete", check())
        f.send("PostToolUse")
        self.assertEqual("unverified", check(False))
        self.assertEqual("degraded", check(failures=1))
        self.assertEqual("verified", check())

    def test_failed_submit_not_healed_by_a_different_callback(self):
        f = self.f
        f.send(prompt="修复并核实")
        with closing(sqlite3.connect(f.home/"logs_2.sqlite")) as db, db:
            db.execute("CREATE TABLE logs(id INTEGER PRIMARY KEY,thread_id,target,ts,feedback_log_body)")
            db.execute("INSERT INTO logs VALUES(1,?,'codex_hook_timing',strftime('%s','now')+10,?)",
                       (f.session, 'event="UserPromptSubmit" plugin="pirten-handoff" ms=2 status=Failed failed=true'))
        f.count(120)
        result = f.relay("doctor")
        self.assertEqual(["UserPromptSubmit"], result["health"]["unrecovered_hooks"])
        self.assertEqual([2, 2], result["failure_ms_range"])
        self.assertIn("unrecovered_hook", result["auto_blockers"])

    def test_stale_callback_drains_without_scheduling_and_honours_cancel(self):
        f = self.f
        f.send(prompt="请继续")
        f.count(190000)
        with patch.object(fixture.h, "superseded", return_value=True), \
                patch.object(fixture.h, "superseding_version", return_value=newer):
            message = str(f.send("PostToolUse"))
            self.assertIn(f"版本 {version}", message)
            self.assertIn(newer, message)
            self.assertIn("重载", message)
            self.assertEqual({}, f.send("Stop", last_assistant_message="还有进度"))
            f.send(prompt=fixture.h.DISARM)
        state = f.read_state()
        self.assertTrue(state["disable_auto"])
        self.assertNotIn("auto_offered", state)
        self.assertEqual(1, state["n"])

    def test_status_exposes_version_check_action(self):
        f = self.f
        f.send(prompt="正式检查")
        f.count(100)
        cache = f.home / "plugins/cache/handoff-local/pirten-handoff" / newer / ".codex-plugin"
        cache.mkdir(parents=True)
        (cache / "plugin.json").write_text(json.dumps({"version": newer}), encoding="utf8")
        status = f.relay("doctor")
        self.assertEqual({"runtime": version, "installed": newer, "status": "version_mismatch",
                          "action": "reload_host"}, status["version_check"])

    def test_live_upgrade_requires_sole_current_turn_and_fresh_desktop_process(self):
        f = self.f
        previous = f.home / version
        for name in (".codex-plugin/plugin.json", "hooks/hooks.json", "hooks/handoff.py"):
            (previous / name).parent.mkdir(parents=True, exist_ok=True)
            (previous / name).write_bytes((fixture.path.parents[1] / name).read_bytes())
        with closing(sqlite3.connect(f.home/"thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id, turn_id, started_at, status, rollout_ordinal)")
            db.execute("INSERT INTO thread_turns VALUES(?,?,100,'inProgress',1)", (f.session, f.turn))
        args = (f.home, previous, f.session)
        with patch.dict(os.environ, CODEX_THREAD_ID=f.session), patch.object(upgrade.time, "time", return_value=170), \
             patch.object(upgrade, "running_sessions", return_value=[f.session]) as active, \
             patch.object(upgrade, "observe_hook", return_value=dict(server=42, started=165)) as observed:
            with self.assertRaises(ValueError):
                upgrade.live_evidence(*args, {f.session: "0.5.0"})
            active.return_value = [f.session, "other"]
            with self.assertRaises(ValueError):
                upgrade.live_evidence(*args, {f.session: None})
            observed.assert_not_called()
            active.return_value = [f.session]
            proof = upgrade.live_evidence(*args, {f.session: None})
            self.assertEqual((version, 42, f.turn), (proof["version"], proof["server"], proof["turn"]))
            for stamp in (99, 101, 171):
                observed.return_value = dict(server=42, started=stamp)
                with self.assertRaises(ValueError):
                    upgrade.live_evidence(*args, {f.session: None})

    def test_release_preview_binds_cache_source_and_running_version(self):
        f = self.f
        f.send(prompt="正式检查")
        f.count(200)
        cache = f.home/"plugins/cache/handoff-local/pirten-handoff"
        (cache/"0.5.0").mkdir(parents=True)
        with closing(sqlite3.connect(f.home/"state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,originator,source,model_provider,model,cwd)")
            db.execute("INSERT INTO threads VALUES(?,'Codex Desktop','vscode','magpie','pirten/test',?)",
                       (f.session, ("\\\\?\\" if os.name == "nt" else "") + str(f.cwd)))
        with closing(sqlite3.connect(f.home/"thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id,status,rollout_ordinal)")
            db.execute("INSERT INTO thread_turns VALUES(?,'inProgress',1)", (f.session,))
        src = fixture.path.parents[1]
        before = upgrade.stage(src, f.home)
        self.assertEqual(version, before["runtime_versions"][f.session])
        with patch.dict(os.environ, CODEX_THREAD_ID=f.session):
            with self.assertRaisesRegex(ValueError, "preview-file"):
                upgrade.stage(src, f.home, True, f.session, True, dict(before, digest="changed"))
            with self.assertRaisesRegex(ValueError, "维护会话版本"):
                upgrade.stage(src, f.home, True, f.session, True, before)
        self.assertFalse((cache/version).exists())

    def test_ordinary_split_preserves_local_work_and_dispatch_capacity(self):
        f = self.f
        f.send(prompt="请实现并验证")
        f.count(100)
        requirements = "[production] 核验安装\n[test] 检查本地数据"
        start = self.task("begin","--objective","验收","--requirements",requirements,"--max-sessions","3")
        work, verify, live = start["mission"]["tasks"]
        self.assertEqual(["[test] 检查本地数据"], verify["acceptance"])
        self.assertEqual(["[production] 核验安装"], live["acceptance"])
        self.assertEqual([verify["id"]], live["depends_on"])
        self.task("handoff","--task",work["id"],ok=False)
        f.count(190000)
        self.assertNotIn("create_thread", str(f.send("PostToolUse")))
        self.assertEqual(0, f.relay("doctor")["mission_detail"]["handoff_slots"])

    def test_budget_handles_latest_spike_and_checkpoint_deduplicates_whitespace(self):
        result = relay.budget_advice(dict(input_window=[100,110,120,40120],tokens=40120,n=6),78,180000)
        self.assertEqual(3,result["estimated_requests"])
        self.assertEqual("context",result["limiting_factor"])
        self.assertTrue(result["prepare"])
        self.task("begin","--objective","执行检查")
        for value, ok in (("Fixture  result",True),("fixture Result",False)):
            self.task("checkpoint","--task","work","--next-step","核对输出",
                      "--evidence",json.dumps([dict(kind="test", value=value,status="passed")]),ok=ok)

    def test_explicit_route_limit_survives_later_http_success(self):
        row = dict(provider="pirten",host="free.pirten.com",ep="/v1/responses",session=self.f.session)
        self.f.log.write_text("\n".join(map(json.dumps,[dict(row,status=400,err="额度耗尽"),
                                                       dict(row,status=200)])),encoding="utf8")
        self.assertTrue(relay.usage_stats(self.f.log,self.f.session).limited)
