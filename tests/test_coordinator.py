"""Offline Desktop events and real packaged CLIs. No model or App transport."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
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

    def start(self, seats=8, requirements="[test] 核实输出", ok=True, mode=None):
        return self.run_task("analyze", "--objective", "验证跨会话执行及复验", "--requirements", requirements,
                             "--max-sessions", str(seats), *(["--mode", mode] if mode else []), ok=ok)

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

    def checkpoint(self, task, value, scope="test"):
        return self.run_task("checkpoint", "--task", task, "--next-step", "核实新的验收依据",
                             "--evidence", json.dumps([proof(value, scope=scope)]))

    def worker(self, task="build"):
        offer = self.assign(task)
        self.f.session = str(uuid4())
        self.bind(task)
        return offer

    def lead_action(self, action, task="build", *args, ok=True):
        return self.run_task(action, "--task", task, "--revision", self.info()["revision"], *args, ok=ok)

    def revise(self, changes, ok=True, revision=None):
        file = self.f.home / "changes.json"
        file.write_text(json.dumps(changes), encoding="utf8")
        return self.run_task("replan", "--changes", str(file), "--reason", "重新核实依赖与当前执行授权",
                             "--revision", revision or self.info()["revision"], ok=ok)

    def apply_input(self, ids, append, new_tasks=None, changes=None, ok=True, task="lead"):
        review = self.status()["source_review"]
        line, = review["pending"]
        data = dict(revision=review["revision"], items={line["key"]: dict(requirements=ids)},
                    append=append, new_tasks=new_tasks or [])
        if changes is not None:
            data["changes"] = changes
        file = self.f.home / "reconcile.json"
        file.write_text(json.dumps(data), encoding="utf8")
        return self.run_task("reconcile", "--task", task, "--review-file", str(file), ok=ok)

    def route_file(self, changes):
        file = self.f.home / "reroute.json"
        file.write_text(json.dumps(changes), encoding="utf8")
        return str(file)

    def test_waypoint_return_and_reroute_last_seat_in_one_commit(self):
        self.start(2, mode="mixed")
        self.plan[0]["executor"] = "worker"
        self.publish()
        self.worker()
        self.submit("build", proof("核对首轮输出和输入数据"))
        self.f.session = self.lead
        before = self.status()
        self.verdict(decision="return", ok=False)
        bad = self.route_file([dict(task="build", executor="lead", depends_on=["build"])])
        opts = ["--decision", "return", "--reason", "需要增加对边界值的独立检查", "--changes"]
        self.lead_action("review", "build", *opts, bad, ok=False)
        self.assertEqual(before, self.status())
        self.lead_action("review", "build", *opts, self.route_file([dict(task="build", executor="lead")]))
        self.lead_action("start-local")
        self.submit("build", proof("重新验收边界输入输出"))
        self.submit("lead", proof("逐项复验最终交付内容"))
        self.assertEqual(2, self.status()["session_count"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_waypoint_delivery_exhaustion_and_local_retry(self):
        self.start(2, mode="mixed")
        self.plan[0]["executor"] = "worker"
        self.publish()
        self.assign()
        opts = ["--reason", "已确认目标未绑定且没有写入"]
        self.lead_action("requeue", "build", *opts)
        self.assign()
        self.lead_action("requeue", "build", *opts, ok=False)
        self.lead_action("requeue", "build", *opts, "--changes",
                         self.route_file([dict(task="build", executor="lead")]))
        self.assertEqual(0, self.info()["dispatch_remaining"])
        self.lead_action("start-local")
        self.submit("build", proof("主会话核实预留失败后的结果"))
        self.submit("lead", proof("复验环境暂时不可用", status="not_run"))
        self.lead_action("requeue", "lead", "--reason", "已确认验收环境恢复可用")
        self.submit("lead", proof("重新核实正式交付文件内容"))
        self.assertEqual(1, self.status()["session_count"])

    def test_waypoint_context_inherits_decisions_and_only_relevant_ancestors(self):
        self.start()
        self.run_task("checkpoint", "--task", "lead", "--next-step", "检查上游",
                      "--decision", "依据样本采用逐行比对", "--evidence", json.dumps([proof("已确认输入按行组织")]))
        self.plan += [dict(self.plan[0], id="child", depends_on=["build"]), dict(self.plan[0], id="peer")]
        self.publish()
        self.worker()
        self.submit("build", proof("核实上游行号输出格式"))
        self.f.session = self.lead
        self.verdict()
        self.worker("child")
        self.checkpoint("child", "子项已对照上游字段")
        before = self.status()
        data = self.env.mission("context", "--task", "child")
        self.assertEqual(["lead", "build", "child"], [r["id"] for r in data["records"]])
        self.assertEqual("依据样本采用逐行比对", data["records"][0]["milestones"][0]["decision"])
        self.assertEqual("核实新的验收依据", data["records"][-1]["next_step"])
        self.assertNotIn(self.assignment, str(data))
        self.assertEqual(before, self.status())
        self.env.mission("context", "--task", "peer", ok=False)
        self.f.session = str(uuid4())
        self.env.mission("context", "--task", "child", ok=False)

    def reshape(self, keys, parts, ok=True):
        return self.run_task("reshape", "--spec", self.route_file(dict(replace=keys, parts=parts)),
                             "--reason", "根据核实的交付范围调整粒度", "--revision", self.info()["revision"], ok=ok)

    def test_waypoint_split_merge_inherits_edges_and_keeps_every_criterion(self):
        self.start(1, mode="local")
        self.plan = [dict(self.plan[0], id="side"), dict(self.plan[0], id="root"),
                     dict(self.plan[0], acceptance=["[test] 正常检查", "[test] 边界检查"], depends_on=["root"]),
                     dict(self.plan[0], id="tail", depends_on=["build"])]
        self.publish()
        self.assertEqual("root", self.info()["schedule"][0]["task"])
        parts = [dict(id=name, title=name, items=[["build", n]], requirements=[1])
                 for n, name in enumerate(["normal", "edge"], 1)]
        before = self.status()
        for invalid in (parts[:1], [parts[0], dict(parts[1], items=parts[0]["items"])]):
            self.reshape(["build"], invalid, ok=False)
            self.assertEqual(before, self.status())
        self.reshape(["build"], parts)
        self.assertEqual(["normal", "edge"], self.info()["waiting_on"]["tail"])
        self.reshape(["normal", "edge"], [dict(id="combined", title="合并验证", requirements=[1],
                                               items=[["normal", 1], ["edge", 1]])])
        self.assertEqual({"tail": ["combined"], "combined": ["root"]}, self.info()["waiting_on"])
        self.assertEqual(self.plan[2]["acceptance"], self.status()["task_list"][3]["acceptance"])
        self.lead_action("start-local", "root")
        self.reshape(["combined"], parts, ok=False)

    def test_waypoint_batch_inspection_is_atomic_and_can_reroute(self):
        self.start(3, mode="mixed")
        self.plan[0]["executor"] = "worker"
        self.plan.append(dict(self.plan[0], id="other"))
        self.publish()
        self.worker()
        self.submit("build", proof("核验首份提交的文件"))
        self.f.session = self.lead
        self.ticket.write_text(uuid4().hex, encoding="ascii")
        self.assignment = self.lead_action("assign", "other", "--token-file", str(self.ticket),
                                           "--defer-review")["assignment"]
        self.f.session = str(uuid4())
        self.bind("other")
        self.submit("other", proof("核对第二份结果的内容"))
        self.f.session = self.lead
        before = self.status()
        rows = [dict(task="build", decision="accept", reason="独立核实首份交付文件"),
                dict(task="other", decision="return", reason="第二项需再核实边界情况")]
        revision = self.info()["revision"]
        def batch(data, *args, ok=False):
            return self.run_task("review-batch", "--verdicts", self.route_file(data),
                                 "--revision", revision, *args, ok=ok)
        batch(rows)
        batch([rows[0], rows[0]])
        self.assertEqual(before, self.status())
        file = self.f.home / "local.json"
        file.write_text(json.dumps([dict(task="other", executor="lead")]), encoding="utf8")
        batch(rows, "--changes", str(file), ok=True)
        batch(rows)
        self.assertEqual(["other"], self.info()["ready_tasks"])
        self.assertEqual("completed", self.status()["task_list"][1]["status"])
        self.lead_action("start-local", "other")
        self.submit("other", proof("独立重做边界条件验收"))
        self.submit("lead", proof("最终核对两份结果及其关联"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def parallel_group(self, *, reserve_last=False, seats=6, desktop=False):
        if desktop:
            self.db = self.history()
            self.add_input(self.db, "核对离线输入")
        self.start(seats, "[review] 核对离线输入", mode="mixed")
        if desktop:
            self.classify("lead", [1])
        self.artifact = self.env.project / "input.txt"
        self.artifact.write_text("v1", encoding="utf8")
        self.plan = [dict(id=k, title=k, executor=worker, requirements=[1],
                          acceptance=["[review] 核对输入和界面"], watch=["input.txt"])
                     for k, worker in (("build", "worker"), ("other", "worker"), ("local", "lead"))]
        self.publish()
        sessions = []
        for name in ("build", "other"):
            self.f.session = self.lead
            self.ticket.write_text(uuid4().hex, encoding="ascii")
            self.assignment = self.lead_action("assign", name, "--token-file", str(self.ticket),
                                               "--parallel-read")["assignment"]
            if reserve_last and name == "other":
                break
            self.f.session = str(uuid4())
            self.bind(name)
            sessions.append(self.f.session)
        return sessions

    def test_waypoint_parallel_readers_exclude_writer_and_collect_concurrent_results(self):
        sessions = self.parallel_group()
        for session, name in zip(sessions, ("build", "other")):
            self.f.session = session
            view = self.env.mission("brief")
            self.assertEqual(("execute_read_only", name), (view["next_action"], view["task"]))
            self.assertEqual(2, len(view["readers"]))
        self.f.session = self.lead
        self.lead_action("start-local", "local", ok=False)
        # Supply a separate CODEX_THREAD_ID to each packaged process.
        def submit_one(pair):
            env = test_bounded.Bounded()
            env.f = test_bounded.hooks.Hooks()
            env.f.home, env.f.cwd, env.f.session = self.f.home, self.f.cwd, pair[1]
            env.project, env.script = self.env.project, self.env.script
            return env.mission("complete", "--task", pair[0], "--summary", "逐项输出已核实",
                               "--evidence", json.dumps([proof("只读核实实际字段" + pair[0], scope="review")]))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertTrue(all(v["ok"] for v in pool.map(submit_one, zip(("build", "other"), sessions))))
        self.assertEqual(["build", "other"], self.info()["submitted_tasks"])
        self.assertEqual([], self.info()["readers"])
        self.verdict()
        self.verdict("other")
        self.lead_action("start-local", "local")
        self.submit("local", proof("主会话对照本地字段", scope="review"))
        self.submit("lead", proof("独立比较全部输入和检查结论", scope="review"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_waypoint_reader_failure_drains_peers_and_preserves_both_failures(self):
        first, second = self.parallel_group()
        self.f.session = first
        self.submit("build", proof("当前审查缺少对照样本", scope="review", status="not_run"))
        self.f.session = second
        self.assertEqual("release", self.env.mission("brief")["next_action"])
        self.submit("other", proof("试图跳过停止条件继续", scope="review"), ok=False)
        self.lead_action("release", "other", "--reason", "已停止，等待复核其他分支",
                         "--next-step", "请核实另一项中断的依据")
        self.f.session = self.lead
        self.assertEqual("blocked", self.status()["status"])
        self.lead_action("defer", "build", "--reason", "已停止且核实只影响部分审查")
        self.assertEqual("blocked", self.status()["status"])
        self.lead_action("defer", "other", "--reason", "已停止且核实只影响另一分支")
        self.assertEqual("dispatch", self.info()["phase"])

    def test_waypoint_changed_file_rejected_during_parallel_review(self):
        first, second = self.parallel_group()
        self.artifact.write_text("v2", encoding="utf8")
        for name, session in zip(("build", "other"), (first, second)):
            self.f.session = session
            self.submit(name, proof("核实更改后的文件证据", scope="review"), ok=False)
        self.assertEqual(2, len(self.info()["readers"]))

    def test_waypoint_file_drift_without_git_and_reused_final_verdict(self):
        file = self.env.project / "result.txt"
        file.write_text("original", encoding="utf8")
        self.start()
        self.plan[0]["watch"] = ["result.txt"]
        self.publish()
        self.worker()
        self.submit("build", proof("独立比较本次版本与期望"))
        self.f.session = self.lead
        file.write_text("changed", encoding="utf8")
        self.verdict(ok=False)
        file.write_text("original", encoding="utf8")
        self.verdict()
        self.submit("lead", proof("逐项检查工作区实际变更与测试日志"), ok=False)
        file.write_text("changed", encoding="utf8")
        self.submit("lead", proof("最后复验实际交付文件"), ok=False)
        self.verdict(decision="return")
        self.worker()
        self.submit("build", proof("复验变更后文件实际内容"))
        self.f.session = self.lead
        self.verdict(ok=False)  # The pre-change verdict is no longer independent evidence.
        self.lead_action("review", "build", "--decision", "accept", "--reason", "第二次重读文件并核对变化后的内容")
        self.submit("lead", proof("独立比较本次版本与期望"), ok=False)
        self.submit("lead", proof("核对当前文件、要求和变更原因"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_waypoint_watch_cannot_escape_or_use_non_review_parallel(self):
        self.start()
        for names in ([], ["../private"], ["a", "a"], ["C:/notes"], [".git/config"]):
            self.plan[0]["watch"] = names
            self.publish(ok=False)
        self.plan[0]["watch"] = ["report"]
        self.publish()
        self.ticket.write_text(uuid4().hex, encoding="ascii")
        self.lead_action("assign", "build", "--token-file", str(self.ticket), "--parallel-read", ok=False)
        self.assertEqual("dispatch", self.info()["phase"])

    def test_stress_second_reader_interrupted_and_reclaimed_without_losing_the_first(self):
        first, second = self.parallel_group(desktop=True)
        self.db.executemany("INSERT INTO thread_turns VALUES(?,?,?,?)", [
            (first, str(uuid4()), "inProgress", 2), (second, str(uuid4()), "interrupted", 3)])
        self.db.commit()
        self.f.session = self.lead
        view = self.env.mission("brief", "--wait", "1")
        self.assertEqual(("inspect_worker", "other", "interrupted", "not_waiting"),
                         (view["next_action"], view["task"], view["worker_turn"], view["wait_reason"]))
        self.assertEqual(second, view["links"]["worker"].split("/")[-1])
        self.lead_action("release", "other", "--previous-session", second, "--force",
                         "--reason", "已核实第二位审查者意外停止", "--next-step", "核查审查中断前的记录")
        self.assertEqual("drain_readers", self.env.mission("brief")["next_action"])
        self.f.session = first
        self.assertEqual("release", self.env.mission("brief")["next_action"])
        self.lead_action("release", "build", "--reason", "另一分支中止后已停止审查",
                         "--next-step", "核对离线输入的现有记录")
        self.assertEqual(["build", "other"], self.info()["blocked_tasks"])

    def test_stress_revoke_unbound_reader_with_active_peer_and_new_input(self):
        first, = self.parallel_group(reserve_last=True, desktop=True)
        self.add_input(self.db, "增加新的核对条件")
        before = self.status()
        self.classify("lead", [1], ok=False)
        self.assertEqual(before, self.status())
        self.assertEqual("inspect_delivery", self.env.mission("brief")["next_action"])
        self.lead_action("requeue", "other", "--reason", "已确认预留未绑定，停止旧派发")
        self.assertEqual("execution", self.info()["phase"])
        self.lead_action("start-local", "local", ok=False)
        self.f.session = str(uuid4())
        self.bind("other", ok=False)
        self.f.session = first
        self.lead_action("release", "build", "--reason", "新增要求影响其他分支",
                         "--next-step", "请主会话对照新增要求调整计划")
        self.f.session = self.lead
        self.lead_action("defer", "build", "--reason", "已核实停写，等新增条件复核")
        self.classify("lead", [2], [dict(task="other", text="[review] 增加新条件")])
        self.assertEqual([1, 2], self.status()["task_list"][2]["requirements"])

    def test_stress_handoff_receipt_survives_peer_failure_only_to_release(self):
        first, second = self.parallel_group()
        self.f.session = first
        self.checkpoint("build", "核对首个只读审查输入", "review")
        marker = self.run_task("handoff", "--task", "build")["marker"]
        note = self.f.home / "reader.md"
        note.write_text("\n".join("- " + k + "　保留原有依据" + (marker if k == "下一步" else "")
                                  for k in hooks.FIELDS + hooks.CONTEXT_FIELDS), encoding="utf8")
        saved = self.f.relay("save", "--summary", str(note), "--repo", self.env.project.name)
        guard = ("--file", saved["file"], "--sha256", saved["sha256"])
        self.f.session = second
        self.run_task("handoff", "--task", "other", ok=False)
        self.submit("other", proof("第二分支的样本缺失", scope="review", status="failed"))
        ref = dict(id="review-run", repo=self.env.project.name)
        progress = mission.progress(self.f.home, self.f.cwd, first, ref)
        self.assertEqual(("handoff_pending", marker), (progress["reason"], progress.get("marker")))
        self.f.session = str(uuid4())
        self.run_task("resume", "--task", "build", *guard, ok=False)
        self.f.relay("check", *guard, "--claim")
        self.run_task("resume", "--task", "build", *guard)
        self.assertEqual("release", self.env.mission("brief")["next_action"])
        self.submit("build", proof("不能用接手绕过同组阻塞", scope="review"), ok=False)
        self.lead_action("release", "build", "--reason", "已核实同组样本异常并停写",
                         "--next-step", "交回由主会话复核两个分支")
        self.assertEqual("blocked", self.status()["status"])
        self.assertEqual(4, self.status()["session_count"])

    def test_stress_deep_graph_and_cycle_detection_are_not_recursion_bound(self):
        self.start(1, mode="local")
        self.plan = [dict(self.plan[0], id=f"n{i}", depends_on=[f"n{i-1}"] if i else [])
                     for i in reversed(range(1200))]
        self.plan += [dict(self.plan[0], id=f"side{i}", depends_on=["n0"]) for i in range(20)]
        self.plan.append(dict(self.plan[0], id="join", depends_on=[f"side{i}" for i in range(20)]))
        self.publish()
        info = self.info()
        top = info["schedule"][0]
        self.assertEqual(("n0", 1200, 21), (top["task"], top["depth"], len(top["unlocks"])))
        error = self.revise([dict(task="n0", depends_on=["join"])], ok=False)
        self.assertIn("循环", error["reason"])
        self.assertEqual(info["revision"], self.info()["revision"])
        self.lead_action("start-local", "n0")
        self.submit("n0", proof("首项输入字段逐一核对通过"))
        self.assertEqual("n1", self.info()["schedule"][0]["task"])

    def test_stress_twelve_handoffs_keep_context_and_last_seat_for_verification(self):
        self.f.relay("config", "--auto-handoff", "project")
        self.start(13, mode="local")
        self.run_task("checkpoint", "--task", "lead", "--next-step", "核实输出定义",
                      "--decision", "逐项比对，防止遗漏边界字段", "--evidence", json.dumps([proof("已核实输入约定")]))
        for i in range(6):
            self.lead = self.relay_once("lead", f"核实第{i+1}组原始要求与限制")
        self.publish()
        self.lead_action("start-local")
        for i in range(6):
            self.lead = self.relay_once("build", f"核实第{i+1}组输出字段和实际内容")
        context = self.env.mission("context", "--task", "build")
        lead, task = context["records"]
        self.assertEqual("逐项比对，防止遗漏边界字段", lead["milestones"][0]["decision"])
        self.assertEqual([7, 6], [len(r["milestones"]) for r in (lead, task)])
        self.assertEqual("核实新的验收依据", task["next_step"])
        self.assertEqual({"1": "[test] 核实输出"}, context["requirements"])
        self.assertEqual(0, context["budget"]["remaining"])
        self.assertEqual(13, len(context["coordination"]["sessions"]))
        self.assertEqual(1, task["attempts"])
        self.checkpoint("build", "已完成最后一项边界条件核对")
        self.run_task("handoff", "--task", "build", ok=False)
        self.submit("build", proof("汇总六组输出与原始字段的差异"))
        self.submit("lead", proof("主会话重新比对所有输入和交付文件"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_stress_budget_drain_cancels_last_reservation_and_keeps_failed_peer(self):
        first, = self.parallel_group(reserve_last=True, seats=3)
        self.lead_action("requeue", "other", "--reason", "首次派发未绑定且已停止")
        self.ticket.write_text(uuid4().hex, encoding="ascii")
        self.assignment = self.lead_action("assign", "other", "--token-file", str(self.ticket),
                                           "--parallel-read")["assignment"]
        self.f.session = first
        self.submit("build", proof("缺少所需原始样本记录", scope="review", status="failed"))
        self.f.session = self.lead
        before = self.status()
        self.assertEqual(0, before["coordination"]["dispatch_remaining"])
        self.lead_action("requeue", "other", "--reason", "派发已核实没有接手", ok=False)
        self.assertEqual(before, self.status())
        self.lead_action("requeue", "other", "--reason", "已核实无人绑定，改由主会话负责",
                         "--changes", self.route_file([dict(task="other", executor="lead")]))
        self.assertEqual("blocked", self.status()["status"])
        self.f.session = str(uuid4())
        self.bind("other", ok=False)
        self.f.session = self.lead
        self.lead_action("start-local", "other", ok=False)
        self.lead_action("requeue", "build", "--reason", "补齐样本并由主会话复查",
                         "--changes", self.route_file([dict(task="build", executor="lead")]))
        for name in ("build", "other", "local"):
            self.lead_action("start-local", name)
            self.submit(name, proof("核对补齐的样本记录" + name, scope="review"))
        self.submit("lead", proof("复查三份证据与原始任务的对应关系", scope="review"))
        status = self.status()
        self.assertEqual("failed", status["task_list"][1]["history"][0]["result"]["evidence"][0]["status"])
        self.assertTrue(status["coverage"]["complete"])

    def test_stress_schema_three_no_rewrite_then_watch_upgrade_and_future_refusal(self):
        db = self.enroll_lead()
        path = Path(self.status()["file"])
        before = path.read_bytes()
        self.assertEqual(3, json.loads(before)["schema"])
        self.env.mission("context", "--task", "lead")
        self.env.mission("brief")
        self.assertEqual(before, path.read_bytes())
        self.add_input(db, "追加离线产物核对")
        self.apply_input([2], [dict(task="report", text="[test] 验收离线产物")],
                         [dict(id="report", title="检查产物", after="build", watch=["report.txt"])])
        self.assertEqual(4, mission._read(path)["schema"])
        self.assertEqual(["report.txt"], self.status()["task_list"][-1]["watch"])
        data = mission._read(path)
        data["schema"] = 99
        path.write_text(json.dumps(data), encoding="utf8")
        before = path.read_bytes()
        self.run_task("status", "--verbose", ok=False)
        self.env.mission("context", "--task", "lead", ok=False)
        self.assertEqual(before, path.read_bytes())

    def test_stress_failed_reader_cannot_be_bypassed_by_withdrawing_during_reconcile(self):
        first, = self.parallel_group(reserve_last=True, desktop=True)
        self.f.session = first
        self.submit("build", proof("首组输入不符合审查条件", scope="review", status="failed"))
        self.f.session = self.lead
        self.add_input(self.db, "新的说明要求")
        before = self.status()
        self.classify("lead", [1], ok=False)
        self.assertEqual(before, self.status())
        self.lead_action("requeue", "other", "--reason", "已核实预留未绑定且停写")
        self.assertEqual("blocked", self.status()["status"])
        self.lead_action("start-local", "local", ok=False)

    def test_stress_review_does_not_recycle_worker_progress_or_archived_verdicts(self):
        self.start()
        self.publish()
        self.worker()
        self.checkpoint("build", "核对第一轮文件和结果字段")
        self.submit("build", proof("首次逐一比对文件所有字段"))
        self.f.session = self.lead
        self.lead_action("review", "build", "--decision", "accept", "--reason", "核对第一轮文件和结果字段",
                         ok=False)
        self.lead_action("review", "build", "--decision", "accept", "--reason", "第一轮主会话复查文件的记录")
        self.verdict(decision="return")
        self.worker()
        self.submit("build", proof("核对第一轮文件和结果字段"), ok=False)
        self.submit("build", proof("依据更新的输入重试并通过"))
        self.f.session = self.lead
        self.verdict()
        for copied in ("第一轮主会话复查文件的记录", "核对第一轮文件和结果字段", "依据更新的输入重试并通过"):
            self.submit("lead", proof(copied), ok=False)
        self.submit("lead", proof("独立重新抽查最终交付的文件"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_multi_parent_addition_and_suspended_input(self):
        db = self.history()
        self.add_input(db, "主会话核实两个独立分支")
        self.start(1, mode="local")
        self.classify("lead", [1])
        self.plan.append(dict(self.plan[0], id="check"))
        self.publish()
        self.lead_action("defer", "build", "--reason", "输入缺失仅影响当前分支")
        self.add_input(db, "增加联合验收并补充暂缓分支的标准")
        extras = [dict(task="join", text="[test] 比对两份结果"), dict(task="build", text="[test] 补充约束")]
        new = [dict(id="join", title="联合验收", after=["build", "check"])]
        self.apply_input([2, 3], extras, new)
        self.assertEqual(["build", "check"], self.info()["waiting_on"]["join"])
        self.assertEqual(["build"], self.info()["deferred_tasks"])
        self.lead_action("start-local", "check")
        self.submit("check", proof("检查独立分支的结果文件"))
        self.assertEqual("waiting", self.info()["phase"])
        self.lead_action("requeue", "build", "--reason", "补充输入已经核对")
        self.lead_action("start-local")
        self.submit("build", proof("核对原始分支的输出记录"), proof("补充约束实际结果已核实", 3, 2))
        self.lead_action("start-local", "join")
        self.submit("join", proof("两份结果逐项核对一致", 2))
        self.submit("lead", *[proof(f"独立验收第{n}项及其来源", n, n) for n in range(1, 4)],
                    confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_overlapping_corrections_reopen_once_and_preserve_unrelated_results(self):
        db = self.history()
        self.add_input(db, "主会话实施并复核全部目标")
        self.start(1, mode="local")
        self.classify("lead", [1])
        self.plan.extend([dict(self.plan[0], id="child", depends_on=["build"]),
                          dict(self.plan[0], id="other")])
        self.publish()
        for row in self.plan:
            self.lead_action("start-local", row["id"])
            self.submit(row["id"], proof("验证原计划执行结果" + row["id"]))
        self.add_input(db, "调整上下游结果并增加格式检查")
        entries = [dict(task=name, text=f"[test] 新增约束{n}", reopen="旧方案不能覆盖新的验收条件")
                   for n, name in enumerate(("build", "child", "build"))]
        self.apply_input([2, 3, 4], entries)
        lead, build, child, other = self.status()["task_list"]
        self.assertEqual([1, 2, 4], build["requirements"])
        self.assertEqual([1, 3], child["requirements"])
        self.assertEqual([1, 1], [len(t["history"]) for t in (build, child)])
        self.assertEqual("completed", other["status"])
        self.assertEqual(["build"], self.info()["ready_tasks"])
        self.assertEqual(4, len(lead["acceptance"]))

    def test_mixed_replan_moves_seat_in_one_transaction_and_preserves_history(self):
        self.start(2, mode="mixed")
        self.plan[0]["executor"] = "worker"
        self.plan.append(dict(self.plan[0], id="audit", executor="lead"))
        self.publish()
        before = self.status()
        old = before["coordination"]["revision"]
        changes = [dict(task="audit", executor="worker", depends_on=["build"]),
                   dict(task="build", executor="lead")]
        self.revise(changes[:1], ok=False)
        self.assertEqual(before, self.status())
        result = self.revise(changes)
        self.assertEqual(["build"], result["ready_tasks"])
        self.assertEqual(1, self.info()["reserved_seats"])
        self.assertEqual("start_local", self.env.mission("brief")["next_action"])
        self.revise([dict(task="audit", executor="lead")], revision=old, ok=False)
        self.assign(ok=False)
        self.lead_action("start-local")
        self.revise([dict(task="audit", executor="lead")], ok=False)
        self.submit("build", proof("本地任务实际校验文件"))
        self.revise([dict(task="build", executor="worker")], ok=False)
        self.worker("audit")
        self.submit("audit", proof("独立检查本地任务交付文件"))
        self.f.session = self.lead
        self.verdict("audit")
        self.submit("lead", proof("按原始约束逐项复核两个结果"))
        result = self.status()
        self.assertEqual(2, result["session_count"])
        self.assertTrue(result["coverage"]["complete"])
        event, = [e for e in result["events"] if e["kind"] == "replanned"]
        self.assertEqual("worker", event["changes"][1]["before"]["executor"])
        self.assertEqual("lead", event["changes"][1]["after"]["executor"])

    def test_replan_rejects_invalid_graph_and_cannot_steal_a_reservation(self):
        self.start(4)
        self.plan.append(dict(self.plan[0], id="child", depends_on=["build"]))
        self.publish()
        before = self.status()
        for change in (dict(executor="lead"), dict(depends_on=["child"]), dict(depends_on=["lead"]),
                       dict(depends_on=["unknown"]), dict(depends_on=["build"]), dict(acceptance=[]),
                       dict(depends_on=[]), dict(depends_on="child")):
            self.revise([dict(task="build", **change)], ok=False)
        self.revise([dict(task="child", depends_on=[]), dict(task="child", depends_on=["build"])], ok=False)
        self.assertEqual(before, self.status())
        self.assign()
        reserved = self.status()
        self.revise([dict(task="child", depends_on=[])], ok=False)
        self.assertEqual(reserved, self.status())
        self.f.session = str(uuid4())
        self.bind()
        self.revise([dict(task="child", depends_on=[])], ok=False)

    def test_source_changes_and_replan_are_atomic_even_at_seat_limit(self):
        db = self.history()
        self.add_input(db, "按原始计划执行")
        self.start(2, mode="mixed")
        self.classify("lead", [1])
        self.plan[0]["executor"] = "worker"
        self.publish()
        self.worker()
        self.submit("build", proof("独立执行方已返回旧验证结果"))
        self.f.session = self.lead
        self.add_input(db, "改由主会话复核修订后的结果")
        append = [dict(task="build", text="[test] 新验收格式", reopen="新增要求影响原输出格式")]
        before = self.status()
        self.apply_input([2], append, ok=False)
        self.apply_input([2], append, changes=[dict(task="build", executor="lead", depends_on=["build"])], ok=False)
        self.assertEqual(before, self.status())
        self.apply_input([2], append, changes=[dict(task="build", executor="lead")])
        self.assertEqual(0, self.info()["reserved_seats"])
        self.lead_action("start-local")
        self.submit("build", proof("按新计划核实执行分支"), proof("核对新的验收输出格式", 2, 2))
        self.submit("lead", proof("复查基础行为符合约定"), proof("单独验证新增的输出格式", 2, 2),
                    confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])
        self.assertEqual(2, self.status()["session_count"])
        self.assertEqual("submitted", self.status()["task_list"][1]["history"][0]["status"])

    def test_replan_cannot_drop_round_order_or_mutate_when_paused(self):
        self.run_task("analyze", "--objective", "主会话复核两轮报告", "--requirements", "[test] 核对报告",
                      "--max-sessions", "1", "--rounds", "2", "--mode", "local")
        self.plan[0]["repeat"] = 2
        self.plan.append(dict(self.plan[0], id="audit", repeat=1))
        self.publish()
        before = self.status()
        self.revise([dict(task="build@r2", depends_on=["audit"])], ok=False)
        self.assertEqual(before, self.status())
        changes = [dict(task="build@r2", depends_on=["build@r1", "audit"])]
        self.run_task("transition", "--status", "paused")
        self.revise(changes, ok=False)
        self.run_task("transition", "--status", "active")
        self.revise(changes)
        self.assertEqual(["build@r1", "audit"], self.info()["waiting_on"]["build@r2"])

    def test_replan_input_invalid_parents_or_cycle_do_not_consume_source(self):
        db = self.enroll_lead()
        self.add_input(db, "补充联合复核步骤")
        additions = [dict(task="joint", text="[test] 补充联合确认")]
        original = self.status()
        for after in ([], ["build", "build"], ["lead"], ["build", "missing"], [None]):
            self.apply_input([2], additions, [dict(id="joint", title="复核", after=after)], ok=False)
        new = [dict(id="joint", title="复核", after="build")]
        self.apply_input([2], additions, new, [dict(task="build", depends_on=["joint"])], ok=False)
        self.assertEqual(original, self.status())
        self.apply_input([2], additions, new)
        self.assertEqual(["build"], self.info()["waiting_on"]["joint"])
        self.assertFalse(self.status()["source_review"]["pending"])

    def test_replan_deferred_branch_requires_explicit_resume_and_keeps_failure(self):
        self.start(2, mode="mixed")
        self.plan[0]["executor"] = "worker"
        self.publish()
        self.worker()
        self.submit("build", proof("原执行方缺少输入文件", status="not_run"))
        self.f.session = self.lead
        changes = [dict(task="build", executor="lead")]
        self.revise(changes, ok=False)
        self.lead_action("defer", "build", "--reason", "核实原执行方已停写，等待输入")
        self.revise(changes)
        self.assertEqual("waiting", self.info()["phase"])
        self.assertEqual([1], self.status()["coverage"]["not_run"])
        self.lead_action("start-local", ok=False)
        self.lead_action("requeue", "build", "--reason", "已核实输入补齐且允许自办")
        self.lead_action("start-local")
        self.submit("build", proof("已核对新输入及计算结果"))
        self.submit("lead", proof("按原始要求另行复验交付物"))
        status = self.status()
        self.assertEqual(2, status["session_count"])
        self.assertTrue(status["coverage"]["complete"])
        self.assertEqual("not_run", status["task_list"][1]["history"][0]["result"]["evidence"][0]["status"])

    def test_analysis_only_can_deliver_but_never_publish_or_assign(self):
        self.start(1, "[production] 正式验收", ok=False, mode="analysis-only")
        self.start(1, "[review] 给出可行性分析", mode="analysis-only")
        self.assertEqual(0, self.info()["reserved_seats"])
        self.plan[0]["acceptance"] = ["[review] 核对分析结论"]
        self.publish(ok=False)
        self.assign(ok=False)
        self.submit("lead", proof("没有提供分析环境证据"), ok=False)
        self.submit("lead", proof("比对接口和依赖给出可行性结论", scope="review"))
        self.assertTrue(self.status()["coverage"]["complete"])
        self.assertEqual(1, self.status()["session_count"])

    def test_analysis_deliverable_needs_reviewed_desktop_sources_even_after_handoff(self):
        self.f.relay("config", "--auto-handoff", "project")
        self.start(2, "[review] 分析计划风险", mode="analysis-only")
        self.lead = self.relay_once("lead", "核实输入范围及验收约定", scope="review")
        self.turn = self.f.turn
        self.assertEqual(0, self.status()["handoff_slots"])
        db = self.history()
        self.add_input(db, "补充原始分析范围")
        self.run_task("reconcile", "--task", "lead")
        evidence = proof("逐项确认交付计划的风险依据", scope="review")
        self.submit("lead", evidence, ok=False)
        self.classify("lead", [2], [dict(task="lead", text="[production] 检查正式输出")], ok=False)
        self.classify("lead", [1])
        self.submit("lead", evidence, ok=False)
        self.submit("lead", evidence, confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_local_plan_has_no_dispatch_and_needs_final_verification(self):
        self.start(1, mode="local")
        self.plan.append(dict(self.plan[0], id="verify", depends_on=["build"]))
        self.publish()
        self.assertEqual("start_local", self.env.mission("brief")["next_action"])
        self.assign(ok=False)
        self.lead_action("start-local", "verify", ok=False)
        self.lead_action("start-local")
        self.assertEqual("local", self.info()["phase"])
        self.assertEqual("execute", self.env.mission("brief")["next_action"])
        self.run_task("requeue", "--task", "build", "--revision", self.info()["revision"],
                      "--reason", "不能抢占仍在执行的自办项", "--force", ok=False)
        self.submit("build", proof("核实本地第一次输出结果"))
        self.assertEqual("verify", self.info()["next_task"])
        self.lead_action("start-local", "verify")
        self.submit("verify", proof("独立比对本地日志和结果"))
        self.assertEqual("final", self.info()["phase"])
        self.submit("lead", proof("独立比对本地日志和结果"), ok=False)
        self.submit("lead", proof("逐项复核运行结果和原始要求"))
        self.assertEqual(1, self.status()["session_count"])
        self.assertEqual(0, mission._read(Path(self.status()["file"]))["dispatch_count"])

    def test_choose_ready_sibling_and_defer_review_without_unlocking_dependents(self):
        self.start(4)
        self.plan.extend([dict(self.plan[0], id="other"), dict(self.plan[0], id="child", depends_on=["other"])])
        self.publish()
        self.assertEqual(["build", "other"], self.info()["ready_tasks"])
        self.worker("other")
        self.submit("other", proof("先行核实第二个独立分支"))
        self.f.session = self.lead
        self.assertEqual(["build"], self.info()["ready_tasks"])
        self.assign("build", ok=False)
        def later(task, ok):
            return self.lead_action("assign", task, "--token-file", str(self.ticket), "--defer-review", ok=ok)
        self.ticket.write_text(uuid4().hex, encoding="ascii")
        later("child", False)
        self.assignment = later("build", True)["assignment"]
        self.verdict("other", ok=False)
        self.f.session = str(uuid4())
        self.bind()
        self.assertEqual("execute", self.env.mission("brief")["next_action"])
        self.submit("build", proof("先行核实第二个独立分支"), ok=False)
        self.submit("build", proof("随后核实第一个独立分支"))
        self.f.session = self.lead
        self.assertEqual(["build", "other"], self.info()["submitted_tasks"])
        self.verdict("build")
        self.assertEqual([], self.info()["ready_tasks"])
        self.verdict("other")
        self.assertEqual(["child"], self.info()["ready_tasks"])
        self.worker("child")
        self.submit("child", proof("核实依赖已验收后的子项"))
        self.f.session = self.lead
        self.verdict("child")
        self.submit("lead", proof("从原始目标独立复验三个分支"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_legacy_coordinator_requires_delegation_and_upgrades_only_on_write(self):
        self.start()
        self.publish()
        path = Path(self.status()["file"])
        old = mission._read(path)
        old["schema"] = 2
        old["coordination"].pop("mode")
        old["tasks"][1].pop("executor")
        path.write_text(json.dumps(old), encoding="utf8")
        before = path.read_bytes()
        self.assertEqual("delegated", self.info()["mode"])
        self.lead_action("start-local", ok=False)
        self.assertEqual(before, path.read_bytes())
        self.worker()
        self.assertEqual(3, mission._read(path)["schema"])
        self.submit("build", proof("核对旧任务执行结果与目标"))
        self.f.session = self.lead
        self.verdict()
        self.submit("lead", proof("按旧目标另做主会话复查"))
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_recovered_local_task_never_reopens_the_old_lead_or_imports_future_input(self):
        db = self.history()
        self.add_input(db, "按原始目标进行本地实施")
        self.start(2, mode="local")
        self.classify("lead", [1])
        self.publish()
        self.lead_action("start-local")
        self.checkpoint("build", "完成自办分支的输入核实")
        old = self.lead
        self.f.session = str(uuid4())
        def recover(ok):
            self.run_task("recover-lead", "--previous-session", old, "--reason", "前主会话已停止",
                          "--revision", self.info()["revision"], ok=ok)
        recover(False)
        db.execute("UPDATE thread_turns SET status='interrupted' WHERE thread_id=?", (old,))
        db.commit()
        recover(True)
        self.lead = self.f.session
        self.assertEqual("execute", self.env.mission("brief")["next_action"])
        self.f.session = old
        self.add_input(db, "已接管后的旧会话无关话题")
        self.submit("build", proof("不能继续提交原主会话结果"), ok=False)
        self.f.session = self.lead
        self.assertFalse(self.status()["source_review"]["pending"])
        self.submit("build", proof("确认恢复自办任务并完成检查"))
        self.submit("lead", proof("核对全部需求和产物所在位置"),
                    confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_local_defer_and_return_never_release_suspended_descendants(self):
        self.start(1, mode="local")
        self.plan.append(dict(self.plan[0], id="child", depends_on=["build"]))
        self.publish()
        self.lead_action("start-local")
        self.submit("build", proof("核实第一版输出的具体内容"))
        self.lead_action("defer", "child", "--reason", "等待该分支单独依赖的输入")
        self.verdict(decision="return")
        self.lead_action("start-local")
        self.submit("build", proof("返工后复核第二版输出内容"))
        self.assertEqual(["child"], self.info()["deferred_tasks"])
        self.assertEqual("waiting", self.info()["phase"])
        self.lead_action("start-local", "child", ok=False)
        self.lead_action("requeue", "child", "--reason", "核实缺失输入已经补齐")
        self.lead_action("start-local", "child")
        self.submit("child", proof("逐一检查子分支新增的输入"))
        self.submit("lead", proof("重新核实原始需求到输出记录"))
        self.assertEqual("completed", self.status()["status"])

    def test_mixed_handoff_moves_local_work_and_lead_together_and_reserves_only_workers(self):
        self.f.relay("config", "--auto-handoff", "project")
        self.start(3, mode="mixed")
        self.publish(ok=False)
        self.plan[0]["executor"] = "lead"
        self.plan += [dict(self.plan[0], id="check", depends_on=["build"], executor="worker"),
                      dict(self.plan[0], id="report", depends_on=["check"])]
        self.publish()
        self.assertEqual(1, self.status()["handoff_slots"])
        self.lead_action("start-local")
        old = self.lead
        self.lead = self.relay_once("build", "逐项核对主会话执行路径")
        view = self.env.mission("brief")
        self.assertEqual(("lead", "execute", "build"), (view["role"], view["next_action"], view["task"]))
        self.assertNotIn("worker", view["links"])
        self.assertEqual(0, view["budget"]["handoff_slots"])
        self.f.session = old
        self.submit("build", proof("旧主会话不得继续完成"), ok=False)
        self.f.session = self.lead
        self.submit("build", proof("接手后逐项验证自办任务"))
        self.lead_action("start-local", "check", ok=False)
        self.worker("check")
        self.submit("check", proof("独立执行方对照运行日志"))
        self.f.session = self.lead
        self.lead_action("start-local", "report", "--defer-review", ok=False)
        self.verdict("check")
        self.lead_action("start-local", "report")
        self.submit("report", proof("重新生成并核实交付清单"))
        self.submit("lead", proof("按原始要求复验全部产物"))
        self.assertTrue(self.status()["coverage"]["complete"])
        self.assertEqual(3, self.status()["session_count"])

    def test_deferred_ready_task_keeps_its_seat_and_suppresses_waiting_hook(self):
        self.f.relay("config", "--auto-handoff", "project")
        self.start(2)
        self.publish()
        self.lead_action("defer", "build", "--reason", "前置审批仅影响此项，已核实停写")
        self.assertEqual("inspect_deferred", self.env.mission("brief")["next_action"])
        self.assertEqual(0, self.status()["handoff_slots"])
        self.assertEqual("waiting_for_dependency", self.f.relay("doctor")["mission_detail"]["reason"])
        self.f.count(hooks.TOKENS)
        self.assertNotIn("create_thread", str(self.f.send("PostToolUse")))
        self.assertNotIn("asked", self.f.read_state())
        self.lead_action("requeue", "build", "--reason", "审批完成可以开始")
        self.worker()
        self.assertEqual(1, self.status()["task_list"][1]["attempts"])

    def test_branch_failure_requires_lead_decision_and_preserves_failure(self):
        self.start(5)
        self.plan.extend([dict(self.plan[0], id="child", depends_on=["build"]),
                          dict(self.plan[0], id="other")])
        self.publish()
        self.worker()
        self.submit("build", proof("外部条件缺失无法验收", status="not_run"))
        why = ["--reason", "核实执行已停写，外部条件只影响本分支"]
        self.lead_action("defer", "build", *why, ok=False)
        self.f.session = self.lead
        self.assertEqual("blocked", self.status()["status"])
        self.assign("other", ok=False)
        self.lead_action("defer", "build", *why)
        self.assertEqual(["other"], self.info()["ready_tasks"])
        self.assertEqual(["build"], self.info()["waiting_on"]["child"])
        self.assign("child", ok=False)
        self.worker("other")
        self.submit("other", proof("不依赖外部条件的路径已验证"))
        self.f.session = self.lead
        self.verdict("other")
        self.assertEqual("waiting", self.info()["phase"])
        self.assertEqual([1], self.status()["coverage"]["not_run"])
        self.submit("lead", proof("不能靠无关结果提前完成"), ok=False)
        self.lead_action("requeue", "build", "--reason", "外部条件已恢复，核实原执行停写")
        self.assertEqual("build", self.info()["next_task"])
        self.assertEqual("not_run", self.status()["task_list"][1]["history"][-1]["result"]["evidence"][0]["status"])
        for task in ("build", "child"):
            self.worker(task)
            self.submit(task, proof("重新核实外部条件下的输出" + task))
            self.f.session = self.lead
            self.verdict(task)
        self.submit("lead", proof("复核全部分支依赖及汇总结果"))
        self.assertTrue(self.status()["coverage"]["complete"])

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

    def relay_once(self, task, milestone, scope="test"):
        f = self.f
        self.checkpoint(task, milestone, scope)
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

    def test_reconcile_reopens_only_changed_branch_and_rejects_stale_acceptance(self):
        self.plan += [dict(self.plan[0], id="child", depends_on=["build"]),
                      dict(self.plan[0], id="sibling")]
        db = self.enroll_lead()
        self.worker("sibling")
        self.submit("sibling", proof("检查无依赖的独立输出结果"))
        self.f.session = self.lead
        self.verdict("sibling")
        self.worker()
        self.submit("build", proof("执行方原始版本结果已返回"))
        self.f.session = self.lead
        revision = self.info()["revision"]
        self.add_input(db, "请调整已回传的结果格式")
        change = dict(task="build", text="[test] 复核新格式")
        before = self.status()
        self.classify("lead", [2], [change], ok=False)
        self.assertEqual(before, self.status())
        change["reopen"] = "原结果格式依据已发生变化"
        self.classify("lead", [2], [change])
        self.verdict(revision=revision, ok=False)
        state = self.status()
        self.assertEqual(["in_progress", "pending", "pending", "completed"],
                         [t["status"] for t in state["task_list"]])
        self.assertEqual("submitted", state["task_list"][1]["history"][0]["status"])
        self.assertEqual([1, 2], state["task_list"][1]["requirements"])
        self.assertEqual(["build"], state["coordination"]["ready_tasks"])
        self.worker()
        self.submit("build", proof("复核原始执行路径与变更"), proof("逐项比对变更后的格式", 2, 2))
        self.f.session = self.lead
        self.verdict()
        self.worker("child")
        self.submit("child", proof("核对依赖分支下游功能输出"))
        self.f.session = self.lead
        self.verdict("child")
        self.add_input(db, "再调整已通过的主分支")
        change["text"] = "[test] 补充输出约束"
        before = self.status()
        self.classify("lead", [3], [change], ok=False)
        self.assertEqual(before, self.status())  # max_attempts protects accepted work

    def test_independent_addition_to_local_plan_keeps_one_seat_and_lead_source(self):
        db = self.history()
        self.add_input(db, "主会话自办任务")
        self.start(1, mode="local")
        self.classify("lead", [1])
        self.publish()
        self.lead_action("start-local")
        self.submit("build", proof("原始需求逐项验收结果"))
        self.add_input(db, "增加一个无依赖分支")
        review = self.status()["source_review"]
        key = review["pending"][0]["key"]
        extra = dict(id="doc", title="检查说明", after=None, executor="worker")
        data = dict(revision=review["revision"], items={key: dict(requirements=[2])},
                    new_tasks=[extra], append=[dict(task="doc", text="[test] 核对说明")])
        file = self.f.home / "changes.json"
        for ok in (False, True):
            file.write_text(json.dumps(data), encoding="utf8")
            self.run_task("reconcile", "--task", "lead", "--review-file", str(file), ok=ok)
            extra["executor"] = "lead"
        self.assertEqual([], self.status()["task_list"][-1]["depends_on"])
        self.lead_action("start-local", "doc")
        self.submit("doc", proof("检查说明与实际行为一致", 2))
        self.submit("lead", proof("核实首项目标及相关文件"), proof("复查说明中的每个字段", 2, 2),
                    confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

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

    def test_release_detects_ended_worker_without_mutating_the_mission(self):
        db = self.enroll_lead()
        self.worker()
        worker = self.f.session
        self.f.session = self.lead
        path = Path(self.status()["file"])
        before = path.read_bytes()
        for n, status in enumerate(("interrupted", "completed", "failed", "inProgress"), 2):
            db.execute("INSERT INTO thread_turns VALUES(?,?,?,?)", (worker, str(uuid4()), status, n))
            db.commit()
            expected = "wait_for_worker" if status == "inProgress" else "inspect_worker"
            view = self.env.mission("brief")
            self.assertEqual(expected, view["next_action"])
            self.assertEqual(status, view["worker_turn"])
            self.assertEqual(status, self.info()["worker_turn"])
            self.assertEqual(before, path.read_bytes())

    def test_release_prevents_worker_from_replanning_sibling_or_extending_plan(self):
        self.plan.append(dict(self.plan[0], id="other"))
        db = self.enroll_lead()
        self.worker()
        worker = self.f.session
        self.f.session = self.lead
        self.add_input(db, "需要复查新模块的其他指标")
        self.f.session = worker
        before = self.status()
        for key, extra in (("other", []), ("audit", [dict(id="audit", title="增加复查", after=None)])):
            self.apply_input([2], [dict(task=key, text="[test] 核实另一个模块")],
                             extra, task="build", ok=False)
            self.assertEqual(before, self.status())

    def release(self, *args, ok=True, revision=None):
        return self.run_task("release", "--task", "build", "--reason", "已停写，需要重新核实上游范围",
                             "--next-step", "检查旧接口与新的验收条件", "--revision",
                             revision or self.info()["revision"], *args, ok=ok)

    def test_release_preserves_pending_input_and_recovers_mixed_work_at_seat_limit(self):
        db = self.history()
        self.add_input(db, "处理原始任务")
        self.start(2, mode="mixed")
        self.classify("lead", [1])
        self.plan[0]["executor"] = "worker"
        self.publish()
        self.assign()
        self.f.session = worker = str(uuid4())
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',1)", (worker, self.turn))
        db.commit()
        self.bind()
        self.checkpoint("build", "核实旧接口调用的实际位置")
        revision = self.info()["revision"]
        self.add_input(db, "需要主会话先检查另一个文件")
        self.release(ok=False, revision=revision)
        self.release()
        self.add_input(db, "已经停写后其他任务的输入")
        self.submit("build", proof("原执行者不再拥有执行权"), ok=False)
        self.assertEqual("read_only", self.env.mission("brief")["next_action"])
        self.f.session = self.lead
        before = self.status()
        self.assertEqual(1, len(before["source_review"]["pending"]))
        self.assertEqual("blocked", before["status"])
        self.assertFalse(before["coverage"]["complete"])
        self.assertEqual([], before["coverage"]["failed"])
        view = self.env.mission("brief")
        self.assertEqual("inspect_return", view["next_action"])
        for private in ("旧接口", "新接口", "已停写", "原始任务", "另一个文件"):
            self.assertNotIn(private, str(view))
        self.verdict(ok=False)
        self.lead_action("requeue", "build", "--reason", "现有名额不能重复派发", ok=False)
        self.assertEqual(before, self.status())
        self.lead_action("defer", "build", "--reason", "原执行会话已停写且只影响本项")
        self.apply_input([2], [dict(task="audit", text="[test] 复查接口记录")],
                         [dict(id="audit", title="核实上游", after=None, executor="lead")],
                         [dict(task="build", executor="lead", depends_on=["audit"])])
        self.lead_action("requeue", "build", "--reason", "复核范围，确认主会话可自行处理")
        state = self.status()
        self.assertEqual(["audit"], self.info()["ready_tasks"])
        task = state["task_list"][1]
        self.assertEqual("核实旧接口调用的实际位置", task["checkpoints"][0]["evidence"][0]["value"])
        self.assertEqual(worker, task["history"][0]["session"])
        note = task["history"][0]["result"]["interruption"]
        self.assertEqual("released", note["kind"])
        self.assertEqual("检查旧接口与新的验收条件", note["next_step"])
        self.lead_action("start-local", "audit")
        self.submit("audit", proof("复查上游调用记录的内容", 2))
        self.lead_action("start-local")
        self.submit("build", proof("核实接口修改后的输出字段"))
        self.submit("lead", proof("独立核实接口规范和结果"), proof("再次核对变更记录的范围", 2, 2),
                    confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])
        self.assertEqual(2, self.status()["session_count"])
        self.assertEqual(2, self.status()["task_list"][1]["attempts"])

    def test_release_requires_the_current_worker_or_verified_interruption(self):
        db = self.enroll_lead()
        self.worker()
        self.f.session, worker = self.lead, self.f.session
        flags = ("--force", "--previous-session", worker)
        before = self.status()
        for args in ((), flags, flags[:1], flags[1:]):
            self.release(*args, ok=False)
        db.execute("INSERT INTO thread_turns VALUES(?,?,'interrupted',2)", (worker, str(uuid4())))
        db.commit()
        self.release("--force", "--previous-session", str(uuid4()), ok=False)
        observed = self.info()["revision"]
        db.execute("INSERT INTO thread_turns VALUES(?,?,'inProgress',3)", (worker, str(uuid4())))
        db.commit()
        self.release(*flags, revision=observed, ok=False)
        self.assertEqual(before["task_list"], self.status()["task_list"])
        db.execute("UPDATE thread_turns SET status='failed' WHERE thread_id=?", (worker,))
        db.commit()
        self.f.session = str(uuid4())
        self.release(*flags, ok=False)
        self.f.session = self.lead
        self.release(*flags)
        self.release(*flags, ok=False)
        self.assertEqual("inspect_return", self.env.mission("brief")["next_action"])
        self.lead_action("requeue", "build", "--reason", "复核前次输出和执行环境")
        self.assertEqual("reclaimed", self.status()["task_list"][1]["history"][0]["result"]["interruption"]["kind"])
        self.worker()
        self.submit("build", proof("检查新的独立执行输出文件"))
        self.f.session = self.lead
        self.verdict()
        self.submit("lead", proof("主会话复验完整结果及依赖"), confirm=self.status()["source_review"]["revision"])
        self.assertTrue(self.status()["coverage"]["complete"])

    def test_release_cannot_bypass_pending_handoff_pause_or_unbound_reservation(self):
        db = self.enroll_lead()
        self.assign()
        self.release(ok=False)
        self.f.session = worker = str(uuid4())
        self.bind()
        self.checkpoint("build", "已对照相关记录和交付文件")
        self.f.session = self.lead
        self.run_task("transition", "--status", "paused")
        self.f.session = worker
        self.release(ok=False)
        self.f.session = self.lead
        self.run_task("transition", "--status", "active")
        self.f.session = worker
        self.run_task("handoff", "--task", "build")
        db.execute("INSERT INTO thread_turns VALUES(?,?,'completed',2)", (worker, str(uuid4())))
        db.commit()
        before = self.status()
        self.release(ok=False)
        self.f.session = self.lead
        self.release("--force", "--previous-session", worker, ok=False)
        self.assertEqual("wait_for_takeover", self.env.mission("brief")["next_action"])
        self.assertEqual(before, self.status())

    def test_release_and_submission_have_one_durable_winner(self):
        self.start()
        self.publish()
        self.worker()
        revision = self.info()["revision"]
        def compete(action):
            try:
                if action == "release":
                    self.release(revision=revision)
                else:
                    self.submit("build", proof("检查实际输出与预期一致"))
                return action
            except AssertionError as error:
                self.assertRegex(str(error), "已变化|有效 claim")
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = [result for result in pool.map(compete, ["release", "submit"]) if result]
        state = self.status()
        expected = "blocked" if winner == "release" else "submitted"
        self.assertEqual(expected, state["task_list"][1]["status"])
        self.assertEqual(1, sum(e["kind"] in ("released", "submitted") for e in state["events"]))
        self.assertEqual(2, state["session_count"])

    def test_release_local_keeps_lead_source_and_attempt_cap(self):
        db = self.history()
        self.add_input(db, "开始自办工作")
        self.start(1, mode="local")
        self.classify("lead", [1])
        self.publish()
        for attempt in (1, 2):
            self.lead_action("start-local")
            self.release()
            before = self.status()
            self.assertEqual(attempt, before["task_list"][1]["attempts"])
            self.lead_action("requeue", "build", "--reason", "检查当前环境后恢复", ok=attempt == 1)
        self.assertEqual(before, self.status())
        self.add_input(db, "继续调整已有项目")
        self.assertEqual(1, len(self.status()["source_review"]["pending"]))
        self.assertEqual(1, self.status()["session_count"])

    def test_brief_wait_is_bounded_read_only_and_only_waits_for_the_lead(self):
        self.start()
        self.publish()
        self.assertEqual("not_waiting", self.env.mission("brief", "--wait", "10")["wait_reason"])
        self.assign()
        path = Path(self.status()["file"])
        before = path.read_bytes()
        for seconds in ("-1", "121", "bad"):
            self.env.mission("brief", "--wait", seconds, ok=False)
        view = self.env.mission("brief", "--wait", "1")
        self.assertEqual("timeout", view["wait_reason"])
        self.assertEqual("wait_for_binding", view["next_action"])
        self.assertEqual(before, path.read_bytes())
        self.f.session = str(uuid4())
        self.assertEqual("not_waiting", self.env.mission("brief", "--wait", "8")["wait_reason"])
        self.bind()
        self.assertEqual("not_waiting", self.env.mission("brief", "--wait", "8")["wait_reason"])

    def test_brief_wait_returns_on_pending_input_and_expired_delivery(self):
        db = self.enroll_lead()
        self.assign()
        path = Path(self.status()["file"])
        state = mission._read(path)
        state["tasks"][1]["reserved_at"] = "2001-01-01T00:00:00+00:00"
        mission._write(path, state)
        before = path.read_bytes()
        expired = self.env.mission("brief", "--wait", "5")
        self.assertEqual(("not_waiting", "inspect_delivery"), (expired["wait_reason"], expired["next_action"]))
        self.add_input(db, "核对最新验收范围")
        pending = self.env.mission("brief", "--wait", "5")
        self.assertEqual(("not_waiting", "lead_reconcile"), (pending["wait_reason"], pending["next_action"]))
        self.assertEqual(before, path.read_bytes())

    def test_brief_wait_reports_change_without_leaking_revision_or_reclaiming(self):
        self.start()
        self.publish()
        self.worker()
        self.f.session, worker = self.lead, self.f.session
        args = argparse.Namespace(project=self.env.project, id="review-run", wait=10)
        def on_wait(seconds):
            self.f.session = worker
            self.submit("build", proof("核实等待期间的执行结果"))
            self.f.session = self.lead
        with patch.object(mission.Path, "cwd", return_value=self.f.cwd), \
                patch.dict(mission.os.environ, CODEX_THREAD_ID=self.lead, CODEX_HOME=str(self.f.home)), \
                patch.object(mission, "time", wraps=mission.time) as clock:
            clock.sleep.side_effect = on_wait
            view = mission.brief(args)
        clock.sleep.assert_called_once()
        self.assertEqual(("changed", "review"), (view["wait_reason"], view["next_action"]))
        self.assertNotIn("revision", str(view))
        self.assertNotIn("等待期间", str(view))
        self.assertEqual(["build"], self.info()["submitted_tasks"])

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
