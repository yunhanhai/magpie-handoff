"""Offline Desktop events and real packaged CLIs. No model or App transport."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import unittest
from uuid import uuid4

import test_bounded
import mission


hooks = test_bounded.hooks.h


def proof(value, n=1, index=1, scope="test", status="passed"):
    return dict(kind="inspection", value=value, scope=scope, status=status, covers=[index], requirements=[n])


class Coordinated(unittest.TestCase):
    def setUp(self):
        self.env = test_bounded.Bounded()
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)
        self.f = self.env.f
        self.lead, self.turn = self.f.session, self.f.turn
        self.f.send(prompt="核实需求和执行交接")
        self.f.count(120)
        self.plan = [dict(id="build", title="执行变更", acceptance=["[test] 检查输出"], requirements=[1])]
        self.ticket = self.f.home / "worker.ticket"

    def run_task(self, action, *args, ok=True):
        if action not in ("claim", "complete", "checkpoint", "handoff", "resume", "status", "plan", "next"):
            args = (*args, "--session", self.f.session)
        return self.env.mission(action, *args, ok=ok)

    def start(self, seats=8, requirements="[test] 核实输出", ok=True):
        return self.run_task("analyze", "--objective", "验证跨会话执行及复验", "--requirements", requirements,
                             "--max-sessions", str(seats), ok=ok)

    def status(self):
        return self.run_task("status", "--verbose")

    def info(self):
        return self.status()["coordination"]

    def publish(self, ok=True, revision=None):
        path = self.f.home / "plan.json"
        path.write_text(json.dumps(self.plan), encoding="utf8")
        return self.run_task("publish", "--tasks", str(path), "--summary", "已核实边界和验证方法",
                             "--revision", revision or self.info()["revision"], ok=ok)

    def assign(self, task="build", ok=True, fresh=True):
        if fresh:
            self.ticket.write_text(uuid4().hex, encoding="ascii")
        result = self.run_task("assign", "--task", task, "--revision", self.info()["revision"],
                               "--token-file", str(self.ticket), ok=ok)
        if ok:
            self.assignment = result["assignment"]
        return result

    def bind(self, task="build", ok=True):
        return self.run_task("bind", "--task", task, "--assignment", self.assignment,
                             "--token-file", str(self.ticket), ok=ok)

    def submit(self, task, *proofs, ok=True, revision=None, confirm=""):
        args = ["--task", task, "--summary", "逐项验收结果已核实", "--evidence", json.dumps(proofs),
                "--confirm-review", confirm]
        if task == "lead":
            args.extend(["--revision", revision or self.info()["revision"]])
        return self.run_task("complete", *args, ok=ok)

    def verdict(self, task="build", decision="accept", ok=True, revision=None):
        return self.run_task("review", "--task", task, "--decision", decision, "--reason",
                             "逐项检查工作区实际变更与测试日志", "--revision",
                             revision or self.info()["revision"], ok=ok)

    def checkpoint(self, task, value):
        return self.run_task("checkpoint", "--task", task, "--next-step", "核实新的验收依据",
                             "--evidence", json.dumps([proof(value)]))

    def worker(self, task="build"):
        offer = self.assign(task)
        self.f.session = str(uuid4())
        self.bind(task)
        return offer

    def new_desktop(self, source, parent, prompt, target):
        f = self.f
        f.session, f.turn = target, str(uuid4())
        f.transcript = f.transcript.with_name("rollout-" + target + ".jsonl")
        f.write_meta(id=target, thread_source="agent_created_thread", session_id=target)
        start = dict(type="task_started", turn_id=f.turn, collaboration_mode_kind="default",
                     turn_attribution=dict(turn_trigger="app_tool_create_thread",
                                           parent_turn_id=parent, turn_id=f.turn))
        ctx = dict(turn_id=f.turn, model="pirten-fix/test", cwd=str(f.cwd), disabled_plugin_ids=[])
        creation = dict(type="function_call_output", namespace="codex_app", name="create_thread",
                        output=f"<codex_delegation>\n<source_thread_id>{source}</source_thread_id>\n"
                               f"<input>{prompt}</input>\n</codex_delegation>")
        with f.transcript.open("a", encoding="utf8") as stream:
            for kind, payload in (("event_msg", start), ("turn_context", ctx), ("response_item", creation)):
                stream.write("\n" + json.dumps(dict(type=kind, payload=payload)))
        f.count(150)

    def relay_once(self, task, milestone):
        f = self.f
        self.checkpoint(task, milestone)
        f.count(hooks.TOKENS)
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        marker = self.run_task("handoff", "--task", task)["marker"]
        note = f.home / "progress.md"
        note.write_text("\n".join("- " + key + "　保留可核实的进度" for key in hooks.FIELDS + hooks.CONTEXT_FIELDS),
                        encoding="utf8")
        saved = f.relay("save", "--summary", str(note), "--repo", self.env.project.name, "--require-context")
        guard = ("--file", saved["file"], "--sha256", saved["sha256"])
        self.assertIn(marker, f.relay("check", *guard)["summary"])
        f.relay("dispatch", *guard)
        target = str(uuid4())
        f.relay("dispatch", *guard, "--created", target)
        self.new_desktop(f.session, f.turn, saved["prompt"], target)
        self.run_task("resume", "--task", task, *guard, ok=False)
        f.relay("check", *guard, "--claim")
        self.assertEqual("linked", self.run_task("resume", "--task", task, *guard)["follow"])
        f.send("PostToolUse")
        self.assertNotIn("user_turn", f.read_state())
        return target

    def test_analysis_chain_worker_chain_and_independent_lead_acceptance(self):
        f = self.f
        f.relay("config", "--auto-handoff", "project")
        self.start()
        self.run_task("handoff", "--task", "lead", ok=False)
        self.relay_once("lead", "比对历史设计和需求边界")
        self.relay_once("lead", "已查明另一个阶段的约束")
        self.lead = self.relay_once("lead", "核对跨模块接口和依赖顺序")
        status = self.status()
        self.assertEqual("analysis", status["coordination"]["phase"])
        self.assertEqual(3, len(status["task_list"][0]["checkpoints"]))
        self.assertEqual(1, status["task_list"][0]["attempts"])
        self.publish()
        offer = self.assign()
        self.new_desktop(f.session, f.turn, offer["prompt"], str(uuid4()))
        self.assertIsNone(hooks.verified_delegation(f.home, f.cwd, f.session, f.transcript))
        self.assertEqual("linked", self.bind()["follow"])
        f.send("PostToolUse")
        self.assertEqual("review-run", f.read_state()["worker_mission"])
        original = f.transcript.read_bytes()
        f.transcript.write_bytes(original.replace(b"review-run", b"wrong-name"))
        self.assertIsNone(hooks.verified_delegation(f.home, f.cwd, f.session, f.transcript))
        f.transcript.write_bytes(original)
        self.relay_once("build", "核实输出文件格式和字段")
        self.submit("build", proof("检查执行会话的版本输出"))
        self.assertEqual("returned", f.relay("doctor")["mission_detail"]["reason"])
        self.verdict(ok=False)
        self.assertEqual("review", self.info()["phase"])
        f.session = self.lead
        self.submit("lead", proof("未允许提前提交的复核"), ok=False)
        self.verdict()
        self.assertEqual("final", self.info()["phase"])
        self.submit("lead", proof("检查执行会话的版本输出"), ok=False)
        self.submit("lead", proof("主会话独立复查全部字段"))
        status = self.status()
        self.assertTrue(status["coverage"]["complete"])
        self.assertEqual("completed", status["status"])
        self.assertEqual(6, status["session_count"])
        self.assertEqual(self.lead, status["coordination"]["lead"])

    def test_plan_guards_and_stale_publication(self):
        self.start(1, ok=False)
        self.start(3, "[test] 检查输出\n[production] 核实正式环境")
        self.run_task("next", ok=False)
        self.submit("lead", proof("主会话伪造提前完成"), ok=False)
        self.assign(ok=False)
        self.publish(ok=False)
        self.plan[0]["requirements"].append(2)
        self.publish(ok=False)
        self.plan[0]["acceptance"].append("[production] 复核正式环境")
        old = self.info()["revision"]
        self.checkpoint("lead", "核实计划必须分环境验收")
        self.publish(False, old)
        self.publish()
        self.publish(False)
        self.run_task("claim", "--task", "build", ok=False)
        self.worker()
        self.submit("build", proof("输出文件字段符合约定"), ok=False)
        self.submit("build", proof("输出文件字段符合约定"), proof("正式运行环境已复核", 2, 2), ok=False)

    def test_concurrent_reservations_single_use_and_stale_reviews(self):
        self.start()
        self.publish()
        revision = self.info()["revision"]
        token = uuid4().hex
        self.ticket.write_text(token, encoding="ascii")
        def attempt(_):
            try:
                return self.run_task("assign", "--task", "build", "--revision", revision,
                                     "--token-file", str(self.ticket))
            except AssertionError as error:
                self.assertIn("已变化", str(error))
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            offers = [v for v in pool.map(attempt, range(2)) if v]
        self.assertEqual(1, len(offers))
        self.assignment = offers[0]["assignment"]
        self.assertNotIn(token, str(offers) + str(self.status()))
        self.bind(ok=False)
        self.f.session = str(uuid4())
        self.ticket.write_text(uuid4().hex, encoding="ascii")
        self.bind(ok=False)
        self.ticket.write_text(token, encoding="ascii")
        self.bind()
        self.bind(ok=False)
        self.submit("build", proof("通过全部验收用例核对"))
        self.f.session = self.lead
        self.verdict(revision=revision, ok=False)
        self.verdict(decision="return")
        self.assign(fresh=False, ok=False)
        self.assign()
        self.f.session = str(uuid4())
        self.run_task("bind", "--task", "build", "--assignment", offers[0]["assignment"],
                      "--token-file", str(self.ticket), ok=False)
        self.bind()
        self.submit("build", proof("通过全部验收用例核对"), ok=False)
        self.submit("build", proof("重新核实增加的输出场景"))
        self.f.session = self.lead
        self.verdict(decision="return", ok=False)
        self.verdict()
        self.assertEqual(1, len(self.status()["task_list"][1]["history"]))
        self.submit("lead", proof("主会话复查重新执行结果"), revision=revision, ok=False)

    def test_return_invalidates_only_descendants_and_budget_is_atomic(self):
        self.start(6)
        self.plan.extend([dict(self.plan[0], id="check", depends_on=["build"]),
                          dict(self.plan[0], id="independent")])
        self.publish()
        for row in self.plan:
            task = row["id"]
            self.worker(task)
            self.submit(task, proof("任务输出检查通过" + task))
            self.f.session = self.lead
            self.verdict(task)
        self.assertEqual("final", self.info()["phase"])
        self.verdict(decision="return")
        state = self.status()
        self.assertEqual(["in_progress", "pending", "pending", "completed"],
                         [t["status"] for t in state["task_list"]])
        self.assertEqual(0, state["handoff_slots"])
        self.verdict("independent", "return", ok=False)
        self.assertEqual(state, self.status())

    def test_expiry_needs_deliberate_recovery_and_blocked_work_keeps_failures(self):
        self.start()
        self.publish()
        self.assign()
        path = Path(self.status()["file"])
        state = mission._read(path)
        state["tasks"][1]["reserved_at"] = "2001-01-01T00:00:00+00:00"
        mission._write(path, state)
        self.assertTrue(self.info()["expired"])
        self.assign(ok=False, fresh=False)
        self.f.session = str(uuid4())
        self.bind(ok=False)
        self.f.session = self.lead
        def retry():
            self.run_task("requeue", "--task", "build", "--revision", self.info()["revision"],
                          "--reason", "已核实无写入且阻断原因已解决")
        retry()
        self.worker()
        self.submit("build", proof("缺少输出文件记录", status="not_run"))
        self.f.session = self.lead
        self.assertEqual("blocked", self.status()["status"])
        retry()
        self.assertEqual("not_run", self.status()["task_list"][1]["history"][-1]["result"]["evidence"][0]["status"])
        self.assertEqual("build", self.info()["next_task"])

    def test_git_state_drift_after_submission_requires_new_review(self):
        subprocess.run(["git", "init", "-q", str(self.env.project)], check=True)
        self.start()
        self.publish()
        self.worker()
        self.submit("build", proof("交付时已检查项目文件"))
        self.f.session = self.lead
        (self.env.project/"changed.txt").write_text("later", encoding="utf8")
        self.verdict(ok=False)
        self.assertEqual("review", self.info()["phase"])
        self.verdict(decision="return")
        self.assertEqual("dispatch", self.info()["phase"])

    def history(self):
        db = sqlite3.connect(self.f.home / "thread_history_1.sqlite")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)")
        db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_type,item_id,item_json,rollout_ordinal)")
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", (self.lead, self.turn))
        db.commit()
        return db

    def test_desktop_input_changes_require_fresh_review_and_final_evidence(self):
        db = self.history()
        def add(text):
            db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,?)",
                       (self.lead, self.turn, str(uuid4()), json.dumps(dict(content=[dict(text=text)])),
                        db.total_changes+2))
            db.commit()
        def reconcile(n, target=None, task="lead"):
            review = self.status()["source_review"]
            line, = review["pending"]
            data = dict(revision=review["revision"], items={line["key"]: dict(requirements=[n])})
            if target:
                data["append"] = [dict(task=target, text=f"[test] 新增要求{n}")]
            file = self.f.home / "review.json"
            file.write_text(json.dumps(data), encoding="utf8")
            self.run_task("reconcile", "--task", task, "--review-file", str(file))
        add("原始输入不得保存到编排")
        self.start()
        self.publish(False)
        reconcile(1)
        old = self.info()["revision"]
        add("增加验收场景")
        self.publish(False, old)
        reconcile(2, "lead")
        self.plan[0]["requirements"].append(2)
        self.publish()
        self.worker()
        add("进行中追加场景")
        evidence = [proof(f"执行结果检查第{n}项", n, min(n, 2)) for n in range(1, 4)]
        self.submit("build", *evidence, ok=False)
        reconcile(3, "build", "build")
        self.submit("build", *evidence)
        self.f.session = self.lead
        self.verdict()
        state = self.status()
        self.assertEqual(3, len(state["task_list"][0]["acceptance"]))
        self.assertNotIn("原始输入不得保存到编排", Path(state["file"]).read_text(encoding="utf8"))
        final = [proof(f"独立复查验收第{n}项", n, n) for n in range(1, 4)]
        self.submit("lead", *final, ok=False)
        self.submit("lead", *final, confirm=state["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_recover_lead_requires_ended_desktop_turn_and_never_reopens_old_owner(self):
        db = self.history()
        self.start()
        self.f.session = str(uuid4())
        def recover(ok):
            return self.run_task("recover-lead", "--previous-session", self.lead,
                                 "--revision", self.info()["revision"], "--reason", "已复核主会话停止写入", ok=ok)
        recover(False)
        db.execute("UPDATE thread_turns SET status='interrupted'")
        db.commit()
        self.assertEqual("analysis", recover(True)["phase"])
        self.assertEqual(self.f.session, self.info()["lead"])
        self.assertEqual(2, self.status()["session_count"])
        recover(False)
        self.f.session = self.lead
        self.publish(False)

    def enroll_lead(self):
        db = self.history()
        self.add_input(db, "原始任务要求")
        self.start()
        self.classify("lead", [1])
        self.publish()
        return db

    def add_input(self, db, value):
        db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,?)",
                   (self.f.session, self.f.turn, str(uuid4()), json.dumps(dict(content=[dict(text=value)])),
                    db.total_changes+2))
        db.commit()

    def classify(self, task, ids, additions=None, ok=True):
        review = self.status()["source_review"]
        line, = review["pending"]
        data = dict(revision=review["revision"], items={line["key"]: dict(requirements=ids)},
                    append=additions or [])
        file = self.f.home / "classify.json"
        file.write_text(json.dumps(data), encoding="utf8")
        self.run_task("reconcile", "--task", task, "--review-file", str(file), ok=ok)

    def test_reservation_change_atomically_revokes_only_an_unbound_assignment(self):
        db = self.enroll_lead()
        self.assign()
        self.add_input(db, "派发后补充要求")
        before = self.info()
        self.assertEqual("lead_reconcile", before["next_action"])
        self.classify("lead", [2], ok=False)
        self.assertEqual(before, self.info())
        self.classify("lead", [2], [dict(task="build", text="[test] 补充检查报告")])
        self.assertEqual("dispatch", self.info()["phase"])
        self.f.session = str(uuid4())
        self.bind(ok=False)
        self.f.session = self.lead
        self.assertEqual([1, 2], self.status()["task_list"][1]["requirements"])
        self.worker()
        self.assertEqual(2, self.status()["session_count"])
        self.f.session = self.lead
        self.add_input(db, "绑定之后的需求只由执行方处理")
        self.classify("lead", [1], ok=False)
        self.assertEqual("execution", self.info()["phase"])

    def test_returned_worker_freezes_its_sources_but_preserves_lead_updates(self):
        db = self.enroll_lead()
        self.assign()
        self.f.session = str(uuid4())
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", (self.f.session, self.f.turn))
        self.add_input(db, "执行会话核对要求")
        self.bind()
        self.classify("build", [1])
        self.submit("build", proof("执行端重新比对输出字段"))
        self.add_input(db, "已经交还后的其他话题")
        self.assertFalse(self.status()["source_review"]["pending"])
        self.f.session = self.lead
        self.add_input(db, "主会话再次更正")
        self.assertEqual(1, len(self.status()["source_review"]["pending"]))
        self.verdict(ok=False)
        db.execute("DELETE FROM thread_items WHERE thread_id<>?", (self.lead,))
        db.commit()
        self.assertTrue(self.status()["source_review"]["removed"])

    def test_parked_lead_alert_waits_for_review_and_worker_needs_new_checkpoint(self):
        f = self.f
        f.relay("config", "--continue-on-stop", "off", "--auto-handoff", "all")
        self.assertEqual("linked", self.start()["follow"])
        self.publish()
        offer = self.assign()
        f.count(hooks.TOKENS)
        self.assertNotIn("create_thread", str(f.send("PostToolUse")))
        self.assertNotIn("asked", f.read_state())
        self.assertEqual("waiting_for_worker", f.relay("doctor")["mission_detail"]["reason"])
        self.new_desktop(f.session, f.turn, offer["prompt"], str(uuid4()))
        self.assertEqual("linked", self.bind()["follow"])
        f.count(hooks.TOKENS)
        self.assertIn("checkpoint", str(f.send("PostToolUse")))
        self.assertNotIn("asked", f.read_state())
        self.checkpoint("build", "已核实执行会话待验收项")
        self.assertIn("create_thread", str(f.send("PostToolUse")))
        self.assertNotIn("create_thread", str(f.send("PostToolUse")))

    def test_pause_and_stop_prevent_execution_and_wrong_owner_mutations(self):
        self.start()
        self.publish()
        self.assign()
        self.run_task("transition", "--status", "paused")
        worker = str(uuid4())
        self.f.session = worker
        self.bind(ok=False)
        self.run_task("transition", "--status", "active", ok=False)
        self.f.session = self.lead
        self.run_task("transition", "--status", "active")
        self.f.session = worker
        self.bind()
        self.f.session = self.lead
        self.run_task("transition", "--status", "stopped")
        self.f.session = worker
        self.submit("build", proof("本轮错误执行成果不得写入"), ok=False)
        self.assertEqual("stopped", self.info()["phase"])

    def test_handoff_budget_cannot_be_taken_by_lead_recovery(self):
        db = self.enroll_lead()
        self.worker()
        self.checkpoint("build", "核实剩余移交条件与执行范围")
        path = Path(self.status()["file"])
        state = mission._read(path)
        state["max_sessions"] = 3
        mission._write(path, state)
        worker = self.f.session
        marker = self.run_task("handoff", "--task", "build")["marker"]
        status = self.status()
        self.assertEqual(0, status["handoff_slots"])
        self.assertEqual(1, status["coordination"]["reserved_seats"])
        db.execute("UPDATE thread_turns SET status='interrupted' WHERE thread_id=?", (self.lead,))
        db.commit()
        self.f.session = str(uuid4())
        self.run_task("recover-lead", "--previous-session", self.lead, "--reason", "旧主会话已结束",
                      "--revision", self.info()["revision"], ok=False)
        self.assertEqual(self.lead, self.info()["lead"])
        note = self.f.data / worker / (str(uuid4()) + ".md")
        body = "\n".join("- " + k + "　" + (marker if k == "下一步" else "已核实")
                         for k in hooks.FIELDS + hooks.CONTEXT_FIELDS)
        hooks.save(note, self.f.cwd, worker, note.stem, body, self.env.project.name)
        checked = self.f.relay("check", "--file", str(note), "--claim")
        self.run_task("resume", "--task", "build", "--file", str(note), "--sha256", checked["sha256"])
        self.assertEqual(3, self.status()["session_count"])

    def test_recovery_guard_even_when_no_worker_source_anchor_exists(self):
        db = self.enroll_lead()
        self.worker()
        worker = self.f.session
        self.f.session = self.lead
        def reclaim(ok):
            self.run_task("requeue", "--force", "--task", "build", "--reason", "核对原执行者已经停写",
                          "--revision", self.info()["revision"], ok=ok)
        reclaim(False)
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',2)", (worker, str(uuid4())))
        db.commit()
        reclaim(False)
        db.execute("UPDATE thread_turns SET status='completed' WHERE thread_id=?", (worker,))
        db.commit()
        reclaim(True)
        self.assertEqual("dispatch", self.info()["phase"])

    def test_dispatch_exhaustion_cannot_discard_last_result(self):
        self.start(2)
        self.publish()
        for _ in range(2):
            self.assign()
            last = self.status()
            self.run_task("requeue", "--task", "build", "--reason", "已核对未绑定目标",
                          "--revision", last["coordination"]["revision"], ok=(_ == 0))
        self.assertEqual(last, self.status())
        self.assertEqual(0, self.info()["dispatch_remaining"])

    def test_brief_is_read_only_role_specific_and_omits_task_details(self):
        self.start()
        self.assertEqual("continue_analysis", self.env.mission("brief")["next_action"])
        self.publish()
        self.assertEqual("assign", self.env.mission("brief")["next_action"])
        offer = self.assign()
        path = Path(self.status()["file"])
        before = path.read_bytes()
        view = self.env.mission("brief")
        self.assertEqual("wait_for_binding", view["next_action"])
        self.assertEqual("codex://threads/" + self.lead, view["links"]["lead"])
        for private in (offer["assignment"], self.ticket.read_text(), str(self.ticket), "核实输出",
                        "已核实边界", "revision", "reservation=", "marker"):
            self.assertNotIn(private, str(view))
        self.assertEqual(before, path.read_bytes())
        self.f.session = worker = str(uuid4())
        self.assertEqual("read_only", self.env.mission("brief")["next_action"])
        self.bind()
        self.assertEqual("execute", self.env.mission("brief")["next_action"])
        self.f.session = self.lead
        self.assertEqual("wait_for_worker", self.env.mission("brief")["next_action"])
        self.f.session = worker
        self.submit("build", proof("逐项比对导出数据符合要求"))
        self.assertEqual("read_only", self.env.mission("brief")["next_action"])
        self.f.session = self.lead
        view = self.env.mission("brief")
        self.assertEqual("review", view["next_action"])
        self.assertEqual("submitted", view["tasks"][1]["status"])
        self.assertNotIn("逐项比对导出数据", str(view))
        self.verdict()
        self.assertEqual("verify", self.env.mission("brief")["next_action"])
        self.submit("lead", proof("独立核对实际交付文件成功"))
        view = self.env.mission("brief")
        self.assertEqual("read_only", view["next_action"])
        self.assertTrue(view["coverage"]["complete"])

    def test_brief_detects_expiration_pause_and_pending_handoff_without_reclaim(self):
        self.start()
        self.publish()
        self.assign()
        path = Path(self.status()["file"])
        state = mission._read(path)
        state["tasks"][1]["reserved_at"] = "2001-01-01T00:00:00+00:00"
        mission._write(path, state)
        before = path.read_bytes()
        self.assertEqual("inspect_delivery", self.env.mission("brief")["next_action"])
        self.assertEqual(before, path.read_bytes())
        self.run_task("requeue", "--task", "build", "--revision", self.info()["revision"],
                      "--reason", "原会话已停止且未绑定")
        self.worker()
        self.checkpoint("build", "执行任务进入下一阶段")
        marker = self.run_task("handoff", "--task", "build")["marker"]
        view = self.env.mission("brief")
        self.assertNotIn(marker, str(view))
        self.assertEqual("read_only", view["next_action"])
        self.f.session = self.lead
        self.assertEqual("wait_for_takeover", self.env.mission("brief")["next_action"])
        self.run_task("transition", "--status", "paused")
        self.assertEqual("inspect_pause", self.env.mission("brief")["next_action"])
        with mission._lock(path):
            self.env.mission("brief", ok=False)
