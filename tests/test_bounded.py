"""Exercise the packaged CLI, real mission files and the Hook's SQLite transaction together."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import unittest
from uuid import uuid4

import test_handoff as hooks


class Bounded(unittest.TestCase):
    def setUp(self):
        self.f = hooks.Hooks()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.project = self.f.cwd / "子仓库"
        self.project.mkdir()
        self.script = hooks.path.parents[1] / "skills/pirten-handoff/scripts/mission.py"
        self.config = self.f.relay("config", "--continue-mode", "both", "--continue-on-stop",
                                   "bounded", "--stop-limit", "3", "--during-requests", "2", "4", "6")

    def mission(self, *args, ok=True, session=None, mission_id="review-run"):
        cmd = [sys.executable, "-X", "utf8", "-I", "-B", str(self.script), *args,
               "--project", str(self.project), "--id", mission_id]
        if args[0] in ("claim", "complete", "checkpoint", "handoff", "resume"):
            cmd.extend(["--session", session or self.f.session])
        result = subprocess.run(cmd, env=dict(os.environ, CODEX_HOME=str(self.f.home),
                                               CODEX_THREAD_ID=self.f.session),
                                cwd=self.f.cwd, capture_output=True, timeout=12)
        self.assertEqual(int(not ok), result.returncode, result.stderr.decode())
        return json.loads(result.stdout if ok else result.stderr)

    def start(self, slots="4", delegate=False):
        if not delegate:
            self.f.send(prompt="完成任务编排并验证")
        self.f.count(100)
        self.mission("init", "--max-sessions", slots, "--objective", "验证执行机制")
        tasks = self.f.home / "tasks.json"
        tasks.write_text(json.dumps([dict(id="first", title="one", acceptance=["test"]),
                                     dict(id="second", title="two", acceptance=["test"],
                                          depends_on=["first"])]), encoding="utf8")
        self.mission("plan", "--tasks", str(tasks))
        result = self.mission("claim", "--task", "first")
        self.assertEqual(result["follow"], "linked")

    def point(self, proof, status="passed", ok=True, action="checkpoint", task="first"):
        evidence = json.dumps([dict(kind="test", value=proof, status=status)])
        field = "--next-step" if action == "checkpoint" else "--summary"
        return self.mission(action, "--task", task, field, "verified", "--evidence", evidence, ok=ok)

    def stop(self, active=False, message="已验证本阶段，仍有下一步", **kwargs):
        return self.f.send("Stop", last_assistant_message=message, stop_hook_active=active, **kwargs)

    def test_config_rejects_unbounded_values_and_preserves_legacy(self):
        self.assertEqual(self.config["stop_limit"], 3)
        self.assertEqual(self.config["during_requests"], [2, 4, 6])
        for values in (("--stop-limit", "0"), ("--stop-limit", "6"), ("--during-requests", "2", "2"),
                       ("--during-requests", "4", "1"), ("--during-requests", "-1")):
            self.f.relay("config", *values, ok=False)
        self.assertEqual(self.f.relay("status")["stop_limit"], 3)
        self.assertEqual(self.f.relay("config", "--continue-on-stop", "once")["stop_limit"], 1)
        self.assertEqual(self.f.relay("config", "--continue-on-stop", "off")["stop_limit"], 0)

    def test_scheduled_exact_counts_without_cross_turn_catch_up(self):
        self.f.relay("config", "--continue-during", "all")
        self.f.send(prompt="完成开发")
        for n in range(1, 8):
            self.f.count(100)
            if n == 4:
                self.f.turn = str(uuid4())
                self.f.send(prompt="再核对")
            reply = self.f.send("PostToolUse")
            self.assertEqual(n in (2, 6), "hookSpecificOutput" in reply)
            self.assertEqual({}, self.f.send("PostToolUse"))
        self.assertEqual([2, 6], self.f.relay("status")["during_sent"])

    def test_plain_request_gets_one_review_not_an_open_loop(self):
        self.f.send(prompt="请继续")
        self.f.count(100)
        self.assertNotIn("decision", self.stop(True))
        self.assertEqual(self.stop()["decision"], "block")
        self.f.count(100)
        self.assertNotIn("decision", self.stop(True))
        self.assertNotIn("decision", self.stop())
        self.f.turn = str(uuid4())
        self.f.send(prompt="为什么请继续没有生效？")
        self.assertNotIn("decision", self.stop())

    def test_repeated_stop_requires_new_evidence_request_and_budget(self):
        self.start()
        self.assertNotIn("decision", self.stop())
        self.point("unit")
        self.assertIn("1/3", self.stop()["reason"])
        self.assertNotIn("decision", self.stop(True))
        self.f.count(200)
        self.point("unit", ok=False)
        self.assertNotIn("decision", self.stop(True))
        self.assertEqual(self.f.relay("status")["stop_reason"], "no_progress")
        self.point("integration")
        self.assertIn("2/3", self.stop(True)["reason"])
        self.point("unit", ok=False)
        self.point("host")
        self.assertNotIn("decision", self.stop(True))
        self.f.count(300)
        self.assertIn("3/3", self.stop(True)["reason"])
        self.f.count(400)
        self.point("review")
        self.assertNotIn("decision", self.stop(True))
        status = self.f.relay("status")
        self.assertEqual((3, "limit", "review-run"),
                         (status["stop_passes"], status["stop_reason"], status["mission"]))

    def test_concurrent_stop_consumes_one_milestone_exactly_once(self):
        self.start()
        self.point("unit")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.stop(), range(2)))
        self.assertEqual(1, sum(item.get("decision") == "block" for item in results))
        self.assertEqual(1, self.f.read_state()["stop_passes"])

    def test_next_claim_and_final_completion(self):
        self.start()
        self.point("one", action="complete")
        self.assertIn("second", self.stop()["reason"])
        self.mission("claim", "--task", "second")
        self.f.count(200)
        self.assertNotIn("decision", self.stop(True))
        self.point("two", action="complete", task="second")
        self.assertNotIn("decision", self.stop(True))
        self.assertEqual("completed", self.f.read_state()["stop_reason"])

    def test_no_dispatch_or_handoff_after_budget_exhausted(self):
        self.f.relay("config", "--auto-handoff", "all")
        self.start(slots="1")
        self.point("one", action="complete")
        self.assertNotIn("decision", self.stop())
        self.assertEqual("max_sessions", self.f.read_state()["stop_reason"])
        self.f.count(hooks.h.TOKENS)
        self.assertNotIn("create_thread", str(self.f.send("PostToolUse")))

    def test_checkpoint_rejects_other_session_and_failed_evidence_blocks(self):
        self.start()
        self.mission("checkpoint", "--task", "first", "--next-step", "test", "--evidence",
                     '[{"kind":"test","value":"unit","status":"passed"}]', session=str(uuid4()), ok=False)
        self.point("unit")
        result = self.point("integration", status="not_run")
        self.assertEqual("blocked", result["mission_status"])
        self.assertNotIn("decision", self.stop())
        self.assertEqual("blocked", self.f.read_state()["stop_reason"])
        self.point("late", ok=False)

    def test_pending_approval_pause_stop_and_concurrent_writer(self):
        self.start()
        self.point("unit")
        for msg in ("等待用户确认", "请确认后继续", "全部完成", "已完成", ""):
            self.assertNotIn("decision", self.stop(message=msg))
        self.assertNotIn("decision", self.stop(permission_mode="plan"))
        self.f.send("SubagentStart", agent_id="child")
        self.assertNotIn("decision", self.stop())
        self.f.send("SubagentStop", agent_id="child")
        self.mission("transition", "--status", "paused")
        self.assertNotIn("decision", self.stop())
        self.point("late", ok=False)
        self.mission("transition", "--status", "stopped")
        self.assertNotIn("decision", self.stop())

    def test_user_steering_failure_and_changed_model_are_not_progress(self):
        self.start()
        self.point("unit")
        self.assertNotIn("decision", self.stop(model="pirten/other"))
        self.f.count(0, status="failed")
        self.assertNotIn("decision", self.stop())
        self.f.turn = str(uuid4())
        self.f.send(prompt="先暂停")
        self.assertNotIn("decision", self.stop())
        self.assertIsNone(self.f.relay("status")["mission"])
        self.f.relay("config", "--auto-handoff", "all")
        self.f.count(hooks.h.TOKENS)
        self.assertNotIn("create_thread", str(self.f.send("PostToolUse")))

    def test_requeue_does_not_reuse_an_earned_pass(self):
        self.start()
        self.point("before retry")
        self.mission("requeue", "--session", self.f.session, "--task", "first", "--reason", "retry")
        self.mission("claim", "--task", "first")
        self.assertNotIn("decision", self.stop())
        self.point("new proof")
        self.assertEqual("block", self.stop()["decision"])

    def test_same_turn_steering_and_new_continue_do_not_spend_stale_proof(self):
        self.start()
        self.point("before steering")
        self.f.send(prompt="进度怎么样")
        self.assertNotIn("decision", self.stop())
        self.mission("transition", "--status", "paused")
        self.f.turn = str(uuid4())
        self.f.send(prompt="请继续")
        self.f.count(100)
        self.assertNotIn("decision", self.stop())
        self.assertEqual("paused", self.f.read_state()["stop_reason"])

    def test_corrupt_or_busy_link_fails_closed_without_dispatch(self):
        self.start()
        self.point("unit")
        path = next((self.f.state / "magpie-handoff/missions").glob("*/review-run.json"))
        lock = path.with_suffix(".json.lock")
        lock.touch()
        self.assertNotIn("decision", self.stop())
        self.assertEqual("busy", self.f.read_state()["stop_reason"])
        lock.unlink()
        path.write_text("{}", encoding="utf8")
        self.assertNotIn("decision", self.stop())
        self.assertEqual("invalid_mission", self.f.read_state()["stop_reason"])

    def test_delegated_mission_requires_current_verified_receipt(self):
        note = self.f.claimed_delegation()
        self.f.relay("config", "--continue-mode", "both")
        self.start(delegate=True)
        self.point("one")
        receipt = note.with_suffix(".claimed")
        receipt.write_text(str(uuid4()), encoding="ascii")
        self.assertNotIn("decision", self.stop())
        receipt.write_text(self.f.session, encoding="ascii")
        self.assertEqual("block", self.stop()["decision"])
        self.assertNotIn("user_turn", self.f.read_state())

    def test_stop_binds_real_marker_before_checksum_and_resume(self):
        self.start()
        self.f.count(hooks.h.TOKENS)
        self.f.send("PostToolUse")
        marker = self.mission("handoff", "--task", "first")["marker"]
        typo = marker.replace("review-run", "review-mistyped")
        message = hooks.h.TITLE + "\n" + "\n".join(
            "- " + k + "　" + (typo if k == "下一步" else "已核对")
            for k in hooks.h.FIELDS + hooks.h.CONTEXT_FIELDS)
        self.stop(message=message)
        source = self.f.session
        self.f.session = str(uuid4())
        result = self.f.relay("check", "--ref", source + "/" + self.f.turn, "--claim")
        self.assertIn(marker, result["summary"])
        self.assertNotIn(typo, result["summary"])
        resumed = self.mission("resume", "--task", "first", "--file", result["file"], "--sha256", result["sha256"])
        self.assertEqual(2, resumed["session_count"])

    def test_automatic_offer_binds_marker_and_dispatches_once_after_retry_budget(self):
        f = self.f
        f.relay("config", "--auto-handoff", "all")
        self.start()
        self.point("verified")
        for _ in range(4):
            f.count(100, status="failed", error="unexpected EOF")
        f.count(hooks.h.TOKENS, status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        marker = self.mission("handoff", "--task", "first")["marker"]
        body = "\n".join("- " + k + "　按核实的进度继续" for k in hooks.h.FIELDS + hooks.h.CONTEXT_FIELDS)
        def save(body, ok):
            note = f.home / "review.md"
            note.write_text(body, encoding="utf-8")
            return f.relay("save", "--require-context", "--repo", self.project.name, "--summary", str(note), ok=ok)
        save(body.replace("下一步　", "下一步　" + marker.replace("first", "other")), False)
        save(body.replace("下一步　", "下一步　" + marker[:-4] + "xyz]"), False)
        saved = save(body, True)
        args = ("--file", saved["file"], "--sha256", saved["sha256"])
        checked = f.relay("check", *args)
        self.assertEqual(1, checked["summary"].count(marker))
        reserved = f.relay("dispatch", *args)
        self.assertEqual("reserved", reserved["handoff_state"])
        self.assertIn(saved["sha256"], reserved["prompt"])
        self.assertIn(saved["file"], reserved["prompt"])
        f.relay("dispatch", *args, ok=False)
        target = str(uuid4())
        self.assertEqual(target, f.relay("dispatch", *args, "--created", target)["target_thread"])
        f.session = target
        f.relay("check", *args, "--claim")
        self.assertEqual(2, self.mission("resume", "--task", "first", *args)["session_count"])

    def test_retry_after_offer_keeps_original_handoff_and_dispatches_once(self):
        f = self.f
        f.relay("config", "--auto-handoff", "all")
        self.start()
        self.point("checked before handoff")
        f.count(hooks.h.TOKENS, status="completed")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        request = str(uuid4())
        for attempt in range(1, 5):
            f.count(hooks.h.TOKENS, request, attempt, status="failed", error="502 EOF")
        f.count(hooks.h.TOKENS, request, 5, status="completed")
        self.assertEqual("awaiting_tool", f.read_state()["last_failure"]["recovery"])
        marker = self.mission("handoff", "--task", "first")["marker"]
        note = f.home / "summary.md"
        note.write_text("\n".join("- " + key + "　按验收记录继续" for key in
                                  hooks.h.FIELDS + hooks.h.CONTEXT_FIELDS), encoding="utf-8")
        saved = f.relay("save", "--require-context", "--repo", self.project.name, "--summary", str(note))
        args = ("--file", saved["file"], "--sha256", saved["sha256"])
        self.assertIn(marker, f.relay("check", *args)["summary"])
        f.relay("dispatch", *args, ok=False)
        for changes in (dict(turn_id=str(uuid4())), dict(model="pirten/other"),
                        dict(agent_id=str(uuid4())), dict(permission_mode="plan")):
            f.send("PostToolUse", **changes)
            self.assertEqual(f.turn, f.read_state()["failed_turn"])
        self.assertEqual({}, f.send("PostToolUse"))
        state = f.read_state()
        self.assertNotIn("failed_turn", state)
        self.assertEqual("success_then_tool", state["last_failure"]["evidence"])
        self.assertEqual((f.turn, "offered"), (state["auto_offered"], state["handoff_state"]))
        self.assertEqual("reserved", f.relay("dispatch", *args)["handoff_state"])
        for _ in range(4):
            f.count(hooks.h.TOKENS, status="failed", error="connection reset")
        f.count(hooks.h.TOKENS, status="completed")
        self.assertEqual({}, f.send("PostToolUse"))
        self.assertEqual(f.turn, f.read_state()["failed_turn"])
        f.relay("dispatch", *args, ok=False)
        target = str(uuid4())
        self.assertEqual(target, f.relay("dispatch", *args, "--created", target)["target_thread"])
        f.session = target
        f.relay("check", *args, "--claim")
        self.assertEqual(2, self.mission("resume", "--task", "first", *args)["session_count"])

    def test_handoff_has_priority_and_dispatch_requires_live_marker(self):
        self.f.relay("config", "--auto-handoff", "all")
        self.start()
        self.point("unit")
        self.assertEqual("block", self.stop()["decision"])
        self.f.count(hooks.h.TOKENS)
        result = self.stop(True)
        self.assertIn("mission.py handoff", result["reason"])
        self.assertIn("create_thread", result["reason"])
        self.assertEqual(1, self.f.read_state()["stop_passes"])
        marker = self.mission("handoff", "--task", "first")["marker"]
        self.point("late", ok=False)
        for value, ok in (("missing", False), (marker, True)):
            note = self.f.data / self.f.session / (str(uuid4()) + ".md")
            body = "\n".join("- " + k + "　" + (value if k == "下一步" else "已核对")
                             for k in hooks.h.FIELDS + hooks.h.CONTEXT_FIELDS)
            saved = hooks.h.save(note, self.f.cwd, self.f.session, note.stem, body, self.project.name)
            result = self.f.relay("dispatch", "--file", str(note), "--sha256", saved["sha256"], ok=ok)
            if ok:
                self.assertEqual("reserved", result["handoff_state"])
