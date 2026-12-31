"""End-to-end mission CLI and Hook checks for acceptance coverage."""
import json
import sqlite3
from uuid import uuid4
from pathlib import Path
import unittest

import test_bounded
import mission


class HandoffSource(unittest.TestCase):
    def test_handoff_intake_requires_matching_receipt_turn_and_input(self):
        env = test_bounded.Bounded()
        env.setUp()
        self.addCleanup(env.doCleanups)
        f = env.f
        source, parent, item = f.session, f.turn, str(uuid4())
        prompt = "优化私有验收流程\n并核对结果"
        note = f.claimed_delegation(prompt, env.project.name)
        f.count(1200)
        db = sqlite3.connect(f.home/"thread_history_1.sqlite")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)")
        db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_type,item_id,item_json,rollout_ordinal)")
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", (f.session, f.turn))
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',10)", (source, parent))
        db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,11)",
                   (source, parent, item, json.dumps(dict(content=[dict(text=prompt)]))))
        db.commit()

        def cli(*args, ok=True):
            return env.mission(*args, mission_id="work-" + parent, ok=ok)

        cli("begin", "--session", f.session, "--objective", "核对流程", "--requirements", "优化流程")
        status = cli("status", "--verbose")
        self.assertEqual(0, status["source_review"]["count"])
        file = Path(status["file"])
        original = file.read_bytes()
        args = ("reconcile", "--task", status["task_list"][0]["id"], "--session", f.session)
        enroll = (*args, "--include-handoff", str(f.transcript))
        cli(*enroll, ok=False)
        db.execute("UPDATE thread_turns SET status='completed' WHERE thread_id=?", (source,))
        db.commit()
        receipt = note.with_suffix(".claimed")
        receipt.write_text(str(uuid4()), encoding="ascii")
        cli(*enroll, ok=False)
        receipt.write_text(f.session, encoding="ascii")
        db.execute("UPDATE thread_items SET item_json=?", (json.dumps(dict(content=[dict(text="改动")])),))
        db.commit()
        cli(*enroll, ok=False)
        self.assertEqual(original, file.read_bytes())
        db.execute("UPDATE thread_items SET item_json=?", (json.dumps(dict(content=[dict(text=prompt)])),))
        db.commit()
        review = cli(*enroll)
        keys = [row["key"] for row in review["pending"]]
        self.assertEqual([f"{source}/{item}/1/{i}" for i in (1, 2)], keys)
        self.assertNotIn("私有", file.read_text(encoding="utf-8"))
        cli(*enroll, ok=False)
        mapping = f.home/"map.json"
        mapping.write_text(json.dumps(dict(revision=review["revision"],
                           items={key:dict(requirements=[1]) for key in keys})), encoding="utf8")
        self.assertFalse(cli(*args, "--review-file", str(mapping))["review"]["unmapped"])
        db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,12)",
                   (f.session, f.turn, str(uuid4()), json.dumps(dict(content=[dict(text="新要求")]))))
        db.commit()
        self.assertEqual(1, len(cli("status", "--verbose")["source_review"]["pending"]))


class SourceReview(unittest.TestCase):
    def setUp(self):
        self.env = test_bounded.Bounded()
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)
        self.f = f = self.env.f
        self.db = sqlite3.connect(f.home/"thread_history_1.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)")
        self.db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", (f.session, f.turn))
        self.db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_type,item_id,item_json,rollout_ordinal)")
        self.add("用户私有输入甲\n用户私有输入乙")
        self.env.start()
        self.file = f.home/"review.json"

    def add(self, text):
        self.db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,?)",
                        (self.f.session,self.f.turn,str(uuid4()),json.dumps(dict(content=[dict(text=text)])),
                         self.db.total_changes+2))
        self.db.commit()

    def state(self):
        return self.env.mission("status", "--verbose")

    def review(self, data=None, ok=True):
        args = ["reconcile", "--task","first","--session",self.f.session]
        if data:
            self.file.write_text(json.dumps(data))
            args.extend(["--review-file",str(self.file)])
        return self.env.mission(*args,ok=ok)

    def finish(self, task, proof, revision="", ok=True):
        return self.env.mission("complete","--task",task,"--summary","逐项核对通过",
                                "--evidence",json.dumps(proof),"--confirm-review",revision,ok=ok)

    def proof(self, n, value):
        return dict(kind="test",scope="test",status="passed",value=value,requirements=[n],covers=[1])

    def test_omitted_lines_new_input_and_fresh_final_review(self):
        review = self.review()
        self.assertEqual(2,len(review["pending"]))
        self.assertNotIn("用户私有输入",Path(self.state()["file"]).read_text(encoding="utf8"))
        a,b = [line["key"] for line in review["pending"]]
        data = dict(revision=review["revision"], items={a:dict(requirements=[1])})
        self.review(data,False)
        proof = self.proof(1,"本地文件逐项比对一致")
        self.finish("first",[proof],ok=False)
        data["items"][b] = dict(requirements=[2])
        data["append"] = [dict(task="second",text="[test] 新增导出检查")]
        self.review(data)
        self.review(data,False)
        self.finish("first",[dict(proof,requirements=[1,2])],ok=False)
        self.finish("first",[proof])
        self.env.mission("claim","--task","second")
        rev = self.state()["source_review"]["revision"]
        proofs = [self.proof(1,"复核初次保存内容一致"),
                  dict(self.proof(2,"导出的三个字段一致"),covers=[2])]
        self.finish("second",proofs,ok=False)
        self.add("后续补充上下文")
        self.finish("second",proofs,rev,False)
        change = self.state()["source_review"]
        self.env.mission("reconcile","--task","second","--session",self.f.session,
                         "--review-file",str(self.file),ok=False)
        data = dict(revision=change["revision"], items={change["pending"][0]["key"]:dict(context="仅补充背景")})
        self.file.write_text(json.dumps(data))
        self.env.mission("reconcile","--task","second","--session",self.f.session,"--review-file",str(self.file))
        self.finish("second",proofs,rev,False)
        self.assertEqual("completed",self.finish("second",proofs,self.state()["source_review"]["revision"])["mission_status"])

    def test_interrupted_turn_enrolment_stops_at_completed_history(self):
        previous = str(uuid4())
        self.db.execute("INSERT INTO thread_turns VALUES(?,?,'completed',-5)", (self.f.session,str(uuid4())))
        self.db.execute("INSERT INTO thread_turns VALUES(?,?,'interrupted',-2)", (self.f.session,previous))
        for ordinal in (-4, -1):
            self.db.execute("INSERT INTO thread_items VALUES(?,?,'userMessage',?,?,?)",
                            (self.f.session,previous,str(uuid4()),json.dumps(dict(content=[dict(text="初始要求")])),ordinal))
        self.db.commit()
        self.assertEqual(2, self.review()["count"])
        args = ("reconcile","--task","first","--session",self.f.session,"--include-interrupted")
        review = self.env.mission(*args)
        self.assertEqual(3, review["count"])
        self.assertEqual([previous], self.env.mission(*args)["interrupted"])
        self.assertEqual([1], review["unmapped"])
        self.assertNotIn("初始要求", Path(self.state()["file"]).read_text(encoding="utf8"))
        self.env.mission("handoff", "--task","first",ok=False)

    def test_extra_step_is_atomic_bounded_and_preserves_the_existing_attempt(self):
        review = self.review()
        a, b = [row["key"] for row in review["pending"]]
        data = dict(revision=review["revision"], items={a:dict(requirements=[1]),b:dict(requirements=[2])},
                    new_tasks=[dict(id="export", title="导出验证", after="first")],
                    append=[dict(task="export",text="[production] 验证导出")])
        self.review(dict(data, append=[]), False)
        self.assertEqual(review, self.review())
        self.review(data)
        state = self.state()
        self.assertEqual(1, state["session_count"])
        self.assertEqual(1, state["handoff_slots"])
        self.assertEqual(["first","export","second"], [row["id"] for row in state["task_list"]])
        self.assertEqual(["first"], state["task_list"][1]["depends_on"])
        self.assertEqual(["[production] 验证导出"], state["task_list"][1]["acceptance"])
        self.add("追加本地检查")
        change = self.review()
        extra = dict(revision=change["revision"],items={change["pending"][0]["key"]:dict(requirements=[3,4])},
                     new_tasks=[dict(id=name, title=name, after="first") for name in ("audit","report")],
                     append=[dict(task=name,text=name) for name in ("audit","report")])
        self.review(extra, False)
        self.assertEqual(change, self.review())

    def test_past_result_cannot_silently_cover_new_input_or_repeated_proof(self):
        review = self.review()
        self.review(dict(revision=review["revision"],items={line["key"]:dict(requirements=[1])
                                                          for line in review["pending"]}))
        self.finish("first",[self.proof(1,"检测报告甲导出成功")])
        self.env.mission("claim","--task","second")
        self.add("增加验收")
        rev = self.state()["source_review"]
        data = dict(revision=rev["revision"],items={rev["pending"][0]["key"]:dict(requirements=[1])})
        self.file.write_text(json.dumps(data))
        self.env.mission("reconcile","--task","second","--session",self.f.session,
                         "--review-file",str(self.file),ok=False)
        self.assertEqual(rev,self.state()["source_review"])

    def test_waiver_never_credited_as_pass_and_unrun_blocks(self):
        review = self.review()
        a,b = [line["key"] for line in review["pending"]]
        self.review(dict(revision=review["revision"],items={
            a:dict(requirements=[1],waiver="用户明确允许跳过第一项"),b:dict(context="补充背景")}))
        proof = dict(self.proof(1,"用户允许跳过本项检查"),status="waived",source=b)
        self.finish("first",[proof],ok=False)
        self.finish("first",[dict(proof,source=a)])
        self.env.mission("claim","--task","second")
        self.finish("second",[dict(self.proof(1,"没有业务触发条件"),status="not_run")])
        report = self.state()
        self.assertEqual("blocked", report["status"])
        self.assertEqual([1], report["coverage"]["not_run"])
        self.assertEqual([1], report["coverage"]["waived"])
        self.assertFalse(report["coverage"]["complete"])

    def test_dynamic_checkpoint_is_once_and_never_dispatches(self):
        self.f.relay("config","--continue-during","all","--auto-handoff","all")
        for value in (10000, 40000, 71000):
            self.f.count(value)
        self.assertIn("第 4 次", str(self.f.send("PostToolUse")))
        self.f.count(99000)
        advice = self.f.send("PostToolUse")
        self.assertIn("checkpoint",str(advice))
        self.assertNotIn("create_thread",str(advice))
        self.assertNotIn("checkpoint",str(self.f.send("PostToolUse")))
        self.assertTrue(self.f.relay("doctor")["budget"]["prepare"])
        self.assertEqual("idle",self.f.relay("status")["handoff_state"])
        self.assertIn("reconcile",str(self.f.send(prompt="再增加导出")))
        self.env.point("通过实际阶段检查")
        self.assertEqual("block",self.env.stop(message="已完成本次修复，仍需执行验收")["decision"])


class Coverage(unittest.TestCase):
    def setUp(self):
        self.env = test_bounded.Bounded()
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)
        self.f = self.env.f
        self.cmd = self.env.mission
        self.assertIn("requirements-file", str(self.f.send(prompt="请继续优化")))
        self.f.count(100)
        self.cmd("init", "--objective", "验证完成门槛", "--requirements",
                 "修复\n[production] 正式验证\n[test] 单元测试")
        plan = self.f.home / "coverage.json"
        plan.write_text(json.dumps([dict(id="work", title="修复", acceptance=["实现", "测试"]),
                                   dict(id="live", title="正式", acceptance=["[production] 实测"],
                                        depends_on=["work"])]), encoding="utf8")
        self.cmd("plan", "--tasks", str(plan))
        self.cmd("claim", "--task", "work")
        self.work = dict(kind="test", status="passed", value="passed checks",
                         covers=[1, 2], requirements=[1, 3], scope="test")
        self.live = dict(kind="host", status="passed", value="desktop evidence", scope="production",
                         requirements=[2], covers=[1])

    def finish(self, task, evidence, ok=True, summary="核对通过"):
        return self.cmd("complete", "--task", task, "--summary", summary,
                        "--evidence", json.dumps([evidence]), ok=ok)

    def advance(self):
        self.assertEqual("planned", self.finish("work", self.work)["mission_status"])
        self.cmd("claim", "--task", "live")

    def test_omission_retains_attempt_and_can_continue_once(self):
        self.env.point("new local proof", task="work")
        before = self.cmd("status", "--verbose")
        saved = Path(before["file"]).read_bytes()
        err = self.finish("work", dict(self.work, covers=[1]), False)
        self.assertIn("covers=[2]", err["reason"])
        self.assertEqual(saved, Path(before["file"]).read_bytes())
        decision = self.env.stop()
        self.assertEqual("block", decision["decision"])
        self.assertIn("coverage", decision["reason"])
        self.f.count(200)
        self.assertNotIn("decision", self.env.stop(True))
        self.assertEqual("no_progress", self.f.read_state()["stop_reason"])
        self.assertEqual(1, self.cmd("status")["session_count"])
        self.advance()

    def test_all_acceptance_passed_cannot_hide_missing_requirement(self):
        self.advance()
        proof = dict(self.live)
        del proof["requirements"]
        self.assertIn("requirements=[2]", self.finish("live", proof, False)["reason"])
        pending = self.cmd("status", "--verbose")
        self.assertEqual([2], pending["coverage"]["missing_requirements"])
        self.assertEqual(["修复", "[production] 正式验证", "[test] 单元测试"], pending["requirement_list"])
        self.assertEqual(pending["coverage"], self.f.relay("status")["mission_detail"]["coverage"])
        self.assertEqual("completed", self.finish("live", self.live)["mission_status"])
        self.assertTrue(self.cmd("status")["coverage"]["complete"])
        self.assertNotIn("decision", self.env.stop())

    def test_wrong_scope_or_partial_claim_cannot_close(self):
        self.advance()
        for scope in ("test", "isolated", "review"):
            self.assertIn("production", self.finish("live", dict(self.live, scope=scope), False)["reason"])
        for summary in ("部分完成", "正式 68/78 未在线复现", "partial", "实测未完成"):
            self.assertIn("摘要", self.finish("live", self.live, False, summary)["reason"])
        self.finish("live", dict(self.live, value="尚未验证"), False)
        self.assertEqual("active", self.cmd("status")["status"])
        self.assertEqual("completed", self.finish("live", self.live, summary="没有未完成项")["mission_status"])

    def test_invalid_proof_mapping_never_releases_owner(self):
        for indices in ([1, 1], [0], [True], [3], [1, "2"], [], "1"):
            self.finish("work", dict(self.work, covers=indices), False)
        self.finish("work", dict(self.work, requirements=[4]), False)
        self.finish("work", dict(self.work, scope="prod"), False)
        self.assertEqual("active", self.cmd("status")["status"])

    def test_single_production_check_requires_matching_environment_even_without_tag(self):
        task = dict(id="live", acceptance=["正式环境实测"])
        state = dict(tasks=[task], requirements="正式环境实测")
        plain = dict(kind="host", value="sample", status="passed")
        for scope in (None, "test", "isolated"):
            with self.assertRaisesRegex(ValueError, "缺少"):
                mission._verify_finish(state, task, "通过", [dict(plain, scope=scope)])
        mission._verify_finish(state, task, "通过", [dict(plain, scope="production")])

    def test_verifying_rejection_is_not_a_production_requirement(self):
        self.assertIsNone(mission._scope("防止隔离结果替代正式实测"))
        self.assertEqual("production", mission._scope("必须在正式环境实测"))
        self.assertEqual("production", mission._scope("[production] 校验会话事件"))

    def test_unrun_blocks_without_crediting_checkpoint_or_previous_attempt(self):
        self.env.point("stage only", task="work")
        self.assertEqual("blocked", self.finish("work", dict(self.work, status="not_run"))["mission_status"])
        self.assertEqual([1, 2, 3], self.cmd("status")["coverage"]["missing_requirements"])
        self.cmd("requeue", "--task", "work", "--session", self.f.session, "--reason", "复查")
        self.cmd("claim", "--task", "work")
        self.finish("work", dict(self.work, requirements=[1]))
        self.cmd("claim", "--task", "live")
        self.assertIn("requirements=[3]", self.finish("live", self.live, False)["reason"])
