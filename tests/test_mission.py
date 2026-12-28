import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/mission.py"
SPEC = importlib.util.spec_from_file_location("mission_under_test", SCRIPT)
mission = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mission)


class MissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.old = os.environ.get("AGENT_SKILL_STATE_DIR")
        os.environ["AGENT_SKILL_STATE_DIR"] = str(self.state)
        self.mission_id = "audit-1"

    def tearDown(self):
        if self.old is None:
            os.environ.pop("AGENT_SKILL_STATE_DIR", None)
        else:
            os.environ["AGENT_SKILL_STATE_DIR"] = self.old
        self.temp.cleanup()

    def args(self, **values):
        base = dict(project=self.project, id=self.mission_id, objective="持续审查并改善项目",
                    requirements="先记录需求，再分阶段完成", requirements_file=None,
                    constraint=["不要扩大授权"], rounds=2, max_sessions=4)
        base.update(values)
        return argparse.Namespace(**base)

    def create_and_plan(self):
        mission.init(self.args())
        tasks = self.root / "tasks.json"
        tasks.write_text(json.dumps([
            {"id": "review", "title": "审查并修复", "acceptance": ["有测试证据"], "repeat": 2},
            {"id": "docs", "title": "复核文档", "acceptance": ["文档与实现一致"], "depends_on": ["review"]},
        ], ensure_ascii=False), encoding="utf-8")
        mission.plan(self.args(tasks=tasks))

    def create_independent_plan(self, max_sessions=4):
        mission.init(self.args(max_sessions=max_sessions))
        tasks = self.root / "independent-tasks.json"
        tasks.write_text(json.dumps([
            {"id": "one", "title": "One", "acceptance": ["ok"]},
            {"id": "two", "title": "Two", "acceptance": ["ok"]},
        ]), encoding="utf-8")
        mission.plan(self.args(tasks=tasks, max_sessions=max_sessions))

    def test_repeated_tasks_are_ordered_and_bounded(self):
        self.create_and_plan()
        result = mission.next_task(self.args(link=True))
        self.assertEqual(result["task"]["id"], "review@r1")
        self.assertIn("codex://threads/new?", result["link"])
        session = str(uuid4())
        claimed = mission.claim(self.args(task="review@r1", session=session))
        self.assertEqual(claimed["session_count"], 1)
        finished = mission.complete(self.args(task="review@r1", session=session,
            summary="已修复并验证", evidence=json.dumps([
                {"kind": "test", "value": "python -m unittest", "status": "passed"}
            ])))
        self.assertEqual(finished["mission_status"], "planned")
        self.assertEqual(mission.next_task(self.args())["task"]["id"], "review@r2")

    def test_failed_evidence_blocks_mission(self):
        self.create_and_plan()
        session = str(uuid4())
        mission.claim(self.args(task="review@r1", session=session))
        result = mission.complete(self.args(task="review@r1", session=session,
            summary="测试未通过", evidence=json.dumps([
                {"kind": "test", "value": "失败", "status": "failed"}
            ])))
        self.assertEqual(result["mission_status"], "blocked")
        with self.assertRaises(ValueError):
            mission.next_task(self.args())

    def test_retry_preserves_failed_evidence_and_consumes_another_slot(self):
        self.create_and_plan()
        owner = str(uuid4())
        mission.claim(self.args(task="review@r1", session=owner))
        evidence = [{"kind": "test", "value": "缺少本地材料", "status": "not_run"}]
        failed = mission.complete(self.args(task="review@r1", session=owner, summary="未测", evidence=evidence))
        self.assertEqual(failed["mission_status"], "blocked")
        mission.requeue(self.args(task="review@r1", session=owner, reason="材料已备齐"))
        second = str(uuid4())
        mission.claim(self.args(task="review@r1", session=second))
        mission.complete(self.args(task="review@r1", session=second, summary="已测",
                                   evidence=[{"kind": "test", "value": "已通过", "status": "passed"}]))
        state = mission.status(self.args(verbose=True))
        self.assertEqual(state["session_count"], 2)
        review = state["task_list"][0]
        self.assertEqual(review["history"][0]["result"]["evidence"], evidence)
        self.assertEqual(review["history"][0]["reason"], "材料已备齐")
        self.assertEqual(review["result"]["summary"], "已测")

    def test_claim_is_exclusive_and_completion_requires_owner(self):
        self.create_and_plan()
        first, second = str(uuid4()), str(uuid4())
        mission.claim(self.args(task="review@r1", session=first))
        with self.assertRaises(ValueError):
            mission.claim(self.args(task="review@r1", session=second))
        with self.assertRaises(ValueError):
            mission.complete(self.args(task="review@r1", session=second,
                summary="错误会话", evidence=json.dumps([
                    {"kind": "test", "value": "ok", "status": "passed"}
                ])))

    def test_max_sessions_stops_dispatch(self):
        self.create_and_plan()
        state = mission._read(mission._path(self.project, self.mission_id))
        state["max_sessions"] = 1
        mission._write(mission._path(self.project, self.mission_id), state)
        mission.claim(self.args(task="review@r1", session=str(uuid4())))
        with self.assertRaises(ValueError):
            mission.next_task(self.args())

    def test_claim_and_bind_respect_reserved_session_capacity(self):
        self.create_independent_plan(max_sessions=1)
        reserved = mission.reserve(self.args(token="capacity-token"))
        with self.assertRaises(ValueError):
            mission.claim(self.args(task="two", session=str(uuid4())))

        state_path = mission._path(self.project, self.mission_id)
        state = mission._read(state_path)
        state["session_count"] = 1
        mission._write(state_path, state)
        with self.assertRaises(ValueError):
            mission.bind(self.args(task=reserved["task"]["id"], token="capacity-token",
                                   session=str(uuid4())))

    def test_independent_tasks_still_dispatch_serially(self):
        self.create_independent_plan()
        owner = str(uuid4())
        mission.reserve(self.args(token="first"))
        for phase in ("reserved", "in_progress"):
            with self.subTest(phase=phase):
                with self.assertRaises(ValueError):
                    mission.next_task(self.args())
                with self.assertRaises(ValueError):
                    mission.reserve(self.args(token="another"))
                with self.assertRaises(ValueError):
                    mission.claim(self.args(task="two", session=str(uuid4())))
                state = mission.status(self.args())
                self.assertEqual(state["tasks"]["active"], 1)
                self.assertEqual(state["dispatch"]["reason"], "busy")
                if phase == "reserved":
                    mission.bind(self.args(task="one", token="first", session=owner))
        mission.complete(self.args(task="one", session=owner, summary="OK",
                                   evidence=[{"kind": "test", "value": "test", "status": "passed"}]))
        self.assertEqual(mission.status(self.args())["dispatch"]["next_task"], "two")

    def test_stop_and_pause_reject_late_completion(self):
        for flag in ("paused", "stopped"):
            with self.subTest(flag=flag):
                self.mission_id = "audit-" + flag
                self.create_independent_plan()
                owner = str(uuid4())
                mission.claim(self.args(task="one", session=owner))
                mission.transition(self.args(status=flag, reason="中止"))
                with self.assertRaises(ValueError):
                    mission.complete(self.args(task="one", session=owner, summary="迟到的报告",
                                               evidence=[{"kind": "test", "value": "test", "status": "passed"}]))
                self.assertEqual(mission.status(self.args())["status"], flag)
                with self.assertRaises(ValueError):
                    mission.next_task(self.args())

    def test_requeue_and_plan_cannot_silently_resume_paused_mission(self):
        self.create_independent_plan()
        owner = str(uuid4())
        mission.claim(self.args(task="one", session=owner))
        mission.transition(self.args(status="paused", reason="wait"))
        plan = self.args(tasks=self.root / "independent-tasks.json", replace=True)
        with self.assertRaises(ValueError):
            mission.plan(plan)
        mission.requeue(self.args(task="one", session=owner, reason="中断"))
        self.assertEqual(mission.status(self.args())["status"], "paused")
        mission.plan(plan)
        self.assertEqual(mission.status(self.args())["status"], "paused")
        mission.transition(self.args(status="active", reason="已复核"))
        self.assertEqual(mission.next_task(self.args())["task"]["id"], "one")

    def test_budget_exhaustion_reports_why_no_dispatch_is_available(self):
        self.create_independent_plan(max_sessions=1)
        owner = str(uuid4())
        mission.claim(self.args(task="one", session=owner))
        mission.complete(self.args(task="one", session=owner, summary="OK",
                                   evidence=[{"kind": "test", "value": "test", "status": "passed"}]))
        state = mission.status(self.args(verbose=True))
        self.assertEqual(state["dispatch"]["reason"], "max_sessions")
        self.assertIsNone(state["dispatch"]["next_task"])
        self.assertEqual(state["requirements"], "先记录需求，再分阶段完成")
        self.assertEqual(state["constraints"], ["不要扩大授权"])

    def test_reservation_prevents_duplicate_dispatch_and_bind_records_session(self):
        self.create_and_plan()
        token = "reservation-a"
        reserved = mission.reserve(self.args(token=token, link=True))
        self.assertEqual(reserved["task"]["id"], "review@r1")
        with self.assertRaises(ValueError):
            mission.reserve(self.args(token="reservation-b"))
        session = str(uuid4())
        bound = mission.bind(self.args(task="review@r1", token=token, session=session))
        self.assertEqual(bound["task"]["status"], "in_progress")
        self.assertEqual(bound["session_count"], 1)

    def test_expired_reservation_is_reclaimed_before_bind(self):
        self.create_and_plan()
        mission.reserve(self.args(token="expired-token"))
        state_path = mission._path(self.project, self.mission_id)
        state = mission._read(state_path)
        state["tasks"][0]["reserved_at"] = "2000-01-01T00:00:00+00:00"
        mission._write(state_path, state)
        with self.assertRaises(ValueError):
            mission.bind(self.args(task="review@r1", token="expired-token", session=str(uuid4())))
        state = mission._read(state_path)
        self.assertEqual(state["tasks"][0]["status"], "pending")

    def test_requeue_requires_owner_or_explicit_force(self):
        self.create_and_plan()
        owner = str(uuid4())
        mission.claim(self.args(task="review@r1", session=owner))
        with self.assertRaises(ValueError):
            mission.requeue(self.args(task="review@r1", session=str(uuid4()), reason="会话中断"))
        result = mission.requeue(self.args(task="review@r1", session=str(uuid4()), reason="会话中断", force=True))
        self.assertEqual(result["task"]["status"], "pending")

    def test_plan_rejects_unknown_dependencies_and_cycles(self):
        mission.init(self.args())
        tasks = self.root / "bad.json"
        tasks.write_text(json.dumps([
            {"id": "first", "title": "A", "acceptance": ["ok"], "depends_on": ["missing"]}
        ]), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "依赖不存在"):
            mission.plan(self.args(tasks=tasks))
        tasks.write_text(json.dumps([
            {"id": "first", "title": "A", "acceptance": ["ok"], "depends_on": ["second"]},
            {"id": "second", "title": "B", "acceptance": ["ok"], "depends_on": ["first"]},
        ]), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "依赖存在循环"):
            mission.plan(self.args(tasks=tasks))

    def test_explicit_dependency_rounds_resolve_single_and_repeated_tasks(self):
        mission.init(self.args())
        tasks = self.root / "explicit.json"
        plan = [
            {"id": "setup", "title": "A", "acceptance": ["ok"]},
            {"id": "review", "title": "B", "repeat": 2, "acceptance": ["ok"],
             "depends_on": ["setup@r1"]},
            {"id": "final", "title": "C", "acceptance": ["ok"], "depends_on": ["review@r2"]},
        ]
        tasks.write_text(json.dumps(plan), encoding="utf-8")
        expanded = mission.plan(self.args(tasks=tasks))["mission"]["tasks"]
        self.assertEqual(expanded[1]["depends_on"], ["setup"])
        self.assertEqual(expanded[-1]["depends_on"], ["review@r2"])
        plan[1]["depends_on"] = ["setup@r2"]
        tasks.write_text(json.dumps(plan), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "依赖的轮次不存在"):
            mission.plan(self.args(tasks=tasks))

    def test_literal_at_r_task_ids_remain_valid_dependencies(self):
        mission.init(self.args())
        tasks = self.root / "literal-at-r.json"
        tasks.write_text(json.dumps([
            {"id": "literal@rlabel", "title": "Literal", "acceptance": ["ok"]},
            {"id": "consumer", "title": "Consumer", "acceptance": ["ok"],
             "depends_on": ["literal@rlabel"]},
        ]), encoding="utf-8")
        mission.plan(self.args(tasks=tasks))
        state = mission._read(mission._path(self.project, self.mission_id))
        consumer = next(item for item in state["tasks"] if item["id"] == "consumer")
        self.assertEqual(consumer["depends_on"], ["literal@rlabel"])
        self.assertEqual(mission.next_task(self.args())["task"]["id"], "literal@rlabel")

    def test_state_directory_inside_project_is_rejected(self):
        old = os.environ.get("AGENT_SKILL_STATE_DIR")
        os.environ["AGENT_SKILL_STATE_DIR"] = str(self.project / "state")
        try:
            with self.assertRaises(ValueError):
                mission.init(self.args())
        finally:
            if old is None:
                os.environ.pop("AGENT_SKILL_STATE_DIR", None)
            else:
                os.environ["AGENT_SKILL_STATE_DIR"] = old

    def test_cli_writes_require_the_current_codex_session(self):
        self.create_and_plan()
        current, forged = str(uuid4()), str(uuid4())
        env = dict(os.environ, AGENT_SKILL_STATE_DIR=str(self.state), CODEX_THREAD_ID=current)
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", "-B", os.fspath(SCRIPT), "claim",
             "--project", os.fspath(self.project),
             "--id", self.mission_id, "--task", "review@r1", "--session", forged],
            env=env, cwd=self.project, capture_output=True, timeout=10,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("当前 Codex 会话 ID", result.stderr.decode())
        state = mission._read(mission._path(self.project, self.mission_id))
        self.assertEqual("pending", state["tasks"][0]["status"])

    def test_blocked_and_stopped_missions_cannot_resume_or_requeue(self):
        self.create_and_plan()
        owner = str(uuid4())
        mission.claim(self.args(task="review@r1", session=owner))
        mission.complete(self.args(task="review@r1", session=owner, summary="失败",
                                   evidence=json.dumps([{"kind": "test", "value": "失败",
                                                         "status": "failed"}])))
        with self.assertRaises(ValueError):
            mission.transition(self.args(status="active", reason="恢复"))
        with self.assertRaises(ValueError):
            mission.transition(self.args(status="paused", reason="绕过阻塞"))

        stop_id = "audit-stop"
        stop_args = self.args(id=stop_id)
        mission.init(stop_args)
        tasks = self.root / "stop-tasks.json"
        tasks.write_text(json.dumps([
            {"id": "work", "title": "Work", "acceptance": ["ok"]},
        ]), encoding="utf-8")
        mission.plan(self.args(id=stop_id, tasks=tasks))
        stop_owner = str(uuid4())
        mission.claim(self.args(id=stop_id, task="work", session=stop_owner))
        mission.transition(self.args(id=stop_id, status="stopped", reason="用户叫停"))
        with self.assertRaises(ValueError):
            mission.transition(self.args(id=stop_id, status="active", reason="恢复"))
        with self.assertRaises(ValueError):
            mission.transition(self.args(id=stop_id, status="paused", reason="绕过停止"))
        with self.assertRaises(ValueError):
            mission.requeue(self.args(id=stop_id, task="work", session=stop_owner,
                                      reason="异常恢复", force=True))

    def test_draft_carries_requirements_and_skills_without_writing_project(self):
        mission.init(self.args(skill=["local-dev-flow"], stop_condition=["证据不足"]))
        result = mission.draft(self.args())
        self.assertIn("local-dev-flow", result["prompt"])
        self.assertIn("先记录需求，再分阶段完成", result["prompt"])
        self.assertIn("证据不足", result["prompt"])
        self.assertIn("max_sessions=4", result["prompt"])
        self.assertIn("rounds=2", result["prompt"])
        self.assertFalse((self.project / "plan.prompt.md").exists())

    def cli(self, action, *arguments, success=True, project=None):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT), action,
             "--project", str(project or self.project), "--id", self.mission_id, *arguments],
            cwd=self.project, env=dict(os.environ, CODEX_THREAD_ID=self.session),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return json.loads(result.stdout if success else result.stderr)

    def test_cli_handoff_from_clean_project_with_private_token_file(self):
        self.session = str(uuid4())
        self.cli("init", "--objective", "核对说明", "--skill", "local-dev-flow",
                 "--stop-condition", "证据不足", "--max-sessions", "1")
        plan = self.root / "tasks.json"
        plan.write_text(json.dumps([{"id": "review", "title": "核对说明", "risk": "禁止改动",
                                    "acceptance": ["目录为空"], "skills": ["magpie-handoff"]}]),
                        encoding="utf-8")
        self.cli("plan", "--tasks", str(plan))
        preview = self.cli("next", "--link")
        self.assertIn("claim", preview["prompt"])
        self.assertEqual(self.cli("status")["tasks"]["active"], 0)
        ticket = self.root / "本地 ticket.txt"
        secret = uuid4().hex
        ticket.write_text(secret + "\n", encoding="utf-8-sig")
        offer = self.cli("reserve", "--token-file", str(ticket), "--link")
        query = parse_qs(urlsplit(offer["link"]).query)
        self.assertEqual(query["path"], [str(self.project)])
        self.assertEqual(query["prompt"], [offer["prompt"]])
        for field in ("bind", "--token-file", str(ticket), "--task review", "禁止改动",
                      "local-dev-flow", "magpie-handoff", "证据不足", "CODEX_THREAD_ID"):
            self.assertIn(field, offer["prompt"])
        self.assertNotIn(secret, json.dumps(offer))
        self.assertNotIn(secret, json.dumps(self.cli("status", "--verbose")))
        self.session = str(uuid4())
        args = ("--task", "review", "--session", self.session)
        self.cli("bind", *args, "--token", "wrong", success=False)
        self.cli("bind", *args, "--token-file", str(ticket))
        self.cli("bind", *args, "--token-file", str(ticket), success=False)
        self.assertEqual(list(self.project.iterdir()), [])
        result = self.cli("complete", *args, "--summary", "已核对",
                          "--evidence", '[{"kind":"check","value":"empty","status":"passed"}]')
        self.assertEqual(result["mission_status"], "completed")

    def test_reservation_prompt_does_not_expose_inline_token(self):
        self.create_and_plan()
        secret = uuid4().hex
        offer = mission.reserve(self.args(token=secret, link=True))
        self.assertIn("--token", offer["prompt"])
        self.assertIn("bind", offer["prompt"])
        self.assertNotIn(secret, offer["prompt"])
        self.assertNotIn(secret, offer["link"])

    def test_token_file_must_stay_outside_project(self):
        self.create_and_plan()
        self.session = str(uuid4())
        path = self.project / "ticket.txt"
        path.write_text(uuid4().hex, encoding="utf-8")
        self.cli("reserve", "--token-file", str(path), success=False)
        self.assertEqual(self.cli("status")["tasks"]["active"], 0)

    def relay(self, *args, body=None):
        relay = SCRIPT.parents[1] / "plugins/pirten-handoff/skills/magpie-handoff/scripts/relay.py"
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", "-B", str(relay), *args],
            cwd=self.project, env=dict(os.environ, CODEX_THREAD_ID=self.session),
            input=body, capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def save_transfer(self, marker, repo="."):
        saved = self.relay("save", "--repo", repo, "--require-context", body=(
            "- 目标与验收　核对项目\n- 已做改动　无\n- 验证结果　已核实\n"
            f"- 下一步　{marker} 继续审查\n- 约束与风险　只读\n"
            "- 阶段进展　第一轮\n- 近期关键操作　核对状态\n"))
        return ("--file", saved["file"], "--sha256", saved["sha256"])

    def test_cli_verified_transfer_is_exclusive_and_keeps_attempt(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, timeout=10)
        self.create_and_plan()
        source, target = str(uuid4()), str(uuid4())
        self.session = source
        owner = ("--task", "review@r1", "--session", source)
        self.cli("claim", *owner)
        transfer = self.cli("handoff", *owner)
        self.assertEqual(self.cli("status")["dispatch"]["reason"], "handoff_pending")
        self.cli("complete", *owner, "--summary", "迟到", "--evidence",
                 '[{"kind":"test","value":"ok","status":"passed"}]', success=False)
        note = self.save_transfer(transfer["marker"])
        self.session = target
        recipient = ("--task", "review@r1", "--session", target)
        self.assertIsNone(self.relay("check", *note)["claimed_by"])
        refused = self.cli("resume", *recipient, *note, success=False)
        self.assertIn("--claim", refused["reason"])
        self.assertFalse(Path(note[1]).with_suffix(".claimed").exists())
        self.assertEqual(self.relay("check", *note, "--claim")["claimed_by"], target)
        self.cli("resume", *recipient, *note[:-1], "0" * 64, success=False)
        self.cli("transition", "--status", "paused")
        self.cli("resume", *recipient, *note, success=False)
        self.cli("transition", "--status", "active")
        resumed = self.cli("resume", *recipient, *note)
        self.assertEqual(resumed["session_count"], 2)
        self.assertEqual(resumed["task"]["attempts"], 1)
        self.cli("resume", *recipient, *note, success=False)
        self.session = source
        self.cli("complete", *owner, "--summary", "迟到", "--evidence",
                 '[{"kind":"test","value":"ok","status":"passed"}]', success=False)
        self.session = target
        self.cli("complete", *recipient, "--summary", "完成", "--evidence",
                 '[{"kind":"test","value":"ok","status":"passed"}]')
        state = self.cli("status", "--verbose")
        self.assertEqual(state["session_count"], 2)
        self.assertEqual(state["dispatch"]["next_task"], "review@r2")
        self.assertEqual([e["kind"] for e in state["events"]][-3:],
                         ["active", "resumed", "completed"])

    def test_transfer_requires_matching_source_marker_and_repo(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, timeout=10)
        self.create_and_plan()
        source, target = str(uuid4()), str(uuid4())
        owner = ("--task", "review@r1", "--session", source)
        self.session = source
        self.cli("claim", *owner)
        marker = self.cli("handoff", *owner)["marker"]
        (self.project / "other").mkdir()
        notes = [self.save_transfer("缺少标记"), self.save_transfer(marker, "other")]
        self.session = str(uuid4())
        notes.append(self.save_transfer(marker))
        self.session = target
        for note in notes:
            self.relay("check", *note, "--claim")
            self.cli("resume", "--task", "review@r1", "--session", target, *note, success=False)
        self.assertEqual(self.cli("status")["session_count"], 1)
        self.assertEqual(self.cli("status")["dispatch"]["reason"], "handoff_pending")

    def test_transfer_checks_budget_and_owner_before_freezing(self):
        self.create_independent_plan(max_sessions=1)
        owner = str(uuid4())
        mission.claim(self.args(task="one", session=owner))
        self.session = str(uuid4())
        self.cli("handoff", "--task", "one", "--session", self.session, success=False)
        self.session = owner
        result = self.cli("handoff", "--task", "one", "--session", owner, success=False)
        self.assertIn("max_sessions", result["reason"])
        self.assertEqual(self.cli("status")["dispatch"]["reason"], "busy")

    def test_manual_root_note_uses_prepared_subproject_snapshot(self):
        child = self.project / "子仓库"
        child.mkdir()
        for directory in (self.project, child):
            subprocess.run(["git", "init", "-q", str(directory)], check=True, timeout=10)
        plan = self.root / "plan.json"
        plan.write_text('[{"id":"review","title":"Review","acceptance":["ok"]}]', encoding="utf-8")
        self.session = str(uuid4())
        self.cli("init", "--objective", "核对目录", project=child)
        self.cli("plan", "--tasks", str(plan), project=child)
        owner = ("--task", "review", "--session", self.session)
        self.cli("claim", *owner, project=child)
        marker = self.cli("handoff", *owner, project=child)["marker"]
        note = self.save_transfer(marker)
        self.session = str(uuid4())
        self.relay("check", *note, "--claim")
        receive = ("--task", "review", "--session", self.session, *note)
        change = child / "new.txt"
        change.write_text("new", encoding="utf-8")
        self.cli("resume", *receive, project=child, success=False)
        self.assertEqual(self.cli("status", project=child)["session_count"], 1)
        change.unlink()
        resumed = self.cli("resume", *receive, project=child)
        self.assertEqual(resumed["session_count"], 2)

    def test_packaged_skill_script_matches_market_script(self):
        packaged = SCRIPT.parents[1] / "plugins/pirten-handoff/skills/magpie-handoff/scripts/mission.py"
        self.assertEqual(hashlib.sha256(Path(mission.main.__code__.co_filename).read_bytes()).digest(), hashlib.sha256(packaged.read_bytes()).digest())


if __name__ == "__main__":
    unittest.main()
