"""Drive the same command line used by a second Codex conversation."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff/skills/magpie-handoff/scripts/relay.py"
SUMMARY = """- 目标与验收　运行两个独立会话
- 已做改动　仅更新了测试说明
- 验证结果　没有运行外部服务
- 下一步　运行测试并检查当前目录
- 约束与风险　只读检查，不推送
"""


class Relay(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / "中文 (A) & B #2"
        self.project.mkdir()
        self.home = self.root / "home"
        self.source = str(uuid4())
        self.target = str(uuid4())

    def cli(self, *args, thread=None, cwd=None, body=None, ok=True, state_env=True):
        env = dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=thread or self.source)
        env.pop("AGENT_SKILL_STATE_DIR", None)
        if state_env and hasattr(self, "state_dir"):
            env["AGENT_SKILL_STATE_DIR"] = str(self.state_dir)
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT), *args],
                                cwd=cwd or self.project, capture_output=True, env=env, timeout=15,
                                input=body.encode() if body is not None else None)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr.decode())
        return json.loads(result.stdout if ok else result.stderr)

    def check(self, saved, *args, **opts):
        return self.cli("check", "--file", saved["file"], "--sha256", saved["sha256"], *args,
                        thread=opts.pop("thread", self.target), **opts)

    def test_new_chat_link_and_read_only_resume(self):
        saved = self.cli("save", body=SUMMARY)
        self.assertEqual(self.home / "magpie-handoff/projects", Path(saved["file"]).parents[2])
        query = parse_qs(urlparse(saved["link"]).query)
        self.assertEqual([str(self.project)], query["path"])
        ref = f"{self.source}/{Path(saved['file']).stem}"
        self.assertEqual([f"$magpie-handoff resume --ref {ref} --sha256 {saved['sha256']}"], query["prompt"])
        self.assertTrue(query["prompt"][0].isascii())
        self.assertNotIn("%E", saved["link"].split("&prompt=")[1])
        via_link = self.cli("check", "--ref", ref, "--sha256", saved["sha256"], thread=self.target)
        self.assertEqual(saved["file"], via_link["file"])
        self.assertEqual(SUMMARY.strip(), via_link["summary"])
        self.assertIsNone(via_link["claimed_by"])
        self.cli("check", "--ref", ref, "--sha256", "0" * 64, thread=self.target, ok=False)
        for invalid in ("../" + ref, ref[:-1], ref + "/extra", ref.replace("/", "\\")):
            self.cli("check", "--ref", invalid, "--claim", thread=self.target, ok=False)
        self.assertIn(saved["file"], saved["prompt"])
        self.assertIn(saved["sha256"], saved["prompt"])
        self.assertIn("全局 AGENTS.md", saved["prompt"])
        self.assertIn("交接摘要中", saved["prompt"])
        self.assertIn("local-dev-flow", saved["prompt"])
        self.assertIn("ui-design-toolkit", saved["prompt"])
        self.assertIn("已启用 Skills", saved["prompt"])
        self.assertIn("不能替代当前规则、权限或 Skill 内容", saved["prompt"])
        self.assertIn("历史对话只作进度证据", saved["prompt"])
        self.assertIn("只读校验通过后", saved["prompt"])
        self.assertIn("子代理已停止写入", saved["prompt"])
        self.assertIn("--claim", saved["prompt"])
        self.assertNotIn("运行测试", saved["link"])
        result = self.check(saved)
        self.assertEqual(result["summary"], SUMMARY.strip())
        self.assertEqual(result["source"], self.source)
        self.assertIsNone(result["claimed_by"])
        self.assertEqual([], list(self.project.iterdir()))
        self.assertFalse(Path(saved["file"]).with_suffix(".claimed").exists())

    def test_configured_storage_groups_projects_and_preserves_legacy_paths(self):
        self.state_dir = self.root / "shared state"
        other = self.root / "other" / self.project.name
        other.mkdir(parents=True)
        info = self.cli("status")
        self.assertFalse(info["observed"])
        self.assertFalse(self.state_dir.exists())
        a = self.cli("save", body=SUMMARY)
        b = self.cli("save", body=SUMMARY, cwd=other)
        folder = Path(a["file"]).parent
        self.assertEqual(folder, Path(info["directory"]))
        self.assertEqual(self.state_dir / "magpie-handoff/projects", folder.parent.parent)
        self.assertNotEqual(folder.parent, Path(b["file"]).parent.parent)
        self.assertTrue(folder.parent.name.startswith("中文-"))
        self.assertFalse(self.home.exists())
        self.assertEqual(self.target, self.check(a, "--claim")["claimed_by"])
        self.state_dir = self.root / "new root"
        self.check(a, thread=str(uuid4()), ok=False)
        self.assertTrue(self.check(b, cwd=other)["ok"])

    def test_hook_environment_fallback_reads_codex_config_state_dir(self):
        self.state_dir = self.root / "config state"
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.toml").write_text(
            "[shell_environment_policy.set]\n"
            f"AGENT_SKILL_STATE_DIR = '{self.state_dir}'\n",
            encoding="utf-8",
        )
        result = self.cli("config", "--auto-handoff", "all", state_env=False)
        self.assertEqual(str(self.state_dir / "magpie-handoff" / "settings.json"), result["file"])
        self.assertEqual("all", result["auto_handoff"])
        self.assertFalse((self.home / "magpie-handoff").exists())

    def test_no_cwd_fallback_when_configured_storage_unavailable(self):
        self.state_dir = "relative"
        self.cli("save", body=SUMMARY, ok=False)
        self.state_dir = self.root / "invalid"
        self.state_dir.touch()
        self.cli("save", body=SUMMARY, ok=False)
        self.assertEqual([], list(self.project.iterdir()))
        self.assertFalse(self.home.exists())

    def test_state_storage_inside_project_is_rejected_for_writes(self):
        self.state_dir = self.project / "state"
        self.cli("save", body=SUMMARY, ok=False)
        self.cli("config", "--auto-handoff", "all", ok=False)
        self.assertEqual([], list(self.project.iterdir()))

    def test_claim_rejects_note_outside_private_state_tree(self):
        saved = self.cli("save", body=SUMMARY)
        forged = self.root / "forged" / self.source / Path(saved["file"]).name
        forged.parent.mkdir(parents=True)
        forged.write_bytes(Path(saved["file"]).read_bytes())
        self.cli("check", "--file", str(forged), "--sha256", saved["sha256"], "--claim", ok=False)
        self.assertFalse(forged.with_suffix(".claimed").exists())

    def test_arm_does_not_create_a_missing_counter(self):
        self.cli("arm", "--turn", str(uuid4()), "--model", "pirten/test", ok=False)
        self.assertFalse(self.home.exists())

    def test_checkpoint_status_does_not_reveal_content_or_claim(self):
        body = SUMMARY + "- 阶段进展　已核实用户新要求\n- 近期关键操作　进行了一次只读检查\n"
        saved = self.cli("save", body=body)
        self.assertEqual(body.strip(), self.check(saved)["summary"])
        status = self.cli("status")
        self.assertEqual(1, status["saved"])
        self.assertTrue(status["last_saved_utc"])
        self.assertFalse(status["receipt_present"])
        self.assertNotIn("已核实用户新要求", str(status))
        self.assertFalse(Path(status["counter"]).exists())
        self.check(saved, "--claim")
        self.assertTrue(self.cli("status")["receipt_present"])
        self.cli("save", body=body + "- 阶段进展　重复\n", ok=False)

    def test_status_reports_thresholds_and_remaining_budget(self):
        saved = self.cli("save", body=SUMMARY)
        status = self.cli("status")
        self.assertEqual(78, status["request_threshold"])
        self.assertEqual(180000, status["token_threshold"])
        self.assertEqual(78, status["requests_remaining"])
        self.assertEqual(180000, status["tokens_remaining"])

    def test_config_sets_persistent_continue_mode_and_status_reports_it(self):
        configured = self.cli("config", "--continue-mode", "both")
        self.assertEqual("both", configured["continue_mode"])
        self.assertTrue(Path(configured["file"]).is_file())
        self.assertEqual("both", self.cli("status")["continue_mode"])

    def test_strict_save_requires_stage_context(self):
        self.cli("save", "--require-context", body=SUMMARY, ok=False)

    def test_settings_update_preserves_unknown_fields_and_refuses_invalid_json(self):
        configured = self.cli("config", "--continue-mode", "both")
        path = Path(configured["file"])
        path.write_text('{"continue_mode":"both","other":17}', encoding="utf-8")
        self.cli("config", "--continue-on-stop", "once")
        settings = json.loads(path.read_bytes())
        self.assertEqual(17, settings["other"])
        self.assertEqual("both", settings["continue_mode"])
        self.assertEqual("once", self.cli("status")["continue_on_stop"])
        path.write_bytes(b"invalid")
        self.cli("config", "--continue-mode", "user", ok=False)
        self.assertEqual(b"invalid", path.read_bytes())

    def test_previous_session_status_recovery_is_project_bound_and_read_only(self):
        import sqlite3
        status = self.cli("status")
        counter = Path(status["counter"])
        counter.parent.mkdir(parents=True)
        db = sqlite3.connect(counter)
        with db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, data TEXT)")
            db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(dict(n=101, tokens=10, hard_stop=True)),))
        db.close()
        before = counter.read_bytes()
        result = self.cli("status", "--thread", self.source, thread=self.target)
        self.assertIn(self.source, parse_qs(urlparse(result["recovery_link"]).query)["prompt"][0])
        self.assertEqual(before, counter.read_bytes())
        self.cli("status", "--thread", self.source, cwd=self.root, ok=False)
        self.cli("status", "--thread", "../" + self.source, ok=False)

    def test_two_claimants_and_same_owner_retry(self):
        saved = self.cli("save", body=SUMMARY)
        self.check(saved, "--claim", thread=self.source, ok=False)
        for _ in range(2):
            self.assertEqual(self.target, self.check(saved, "--claim")["claimed_by"])
        self.check(saved, "--claim", thread=str(uuid4()), ok=False)
        self.check(saved, thread=str(uuid4()), ok=False)

    def test_wrong_directory_does_not_claim(self):
        saved = self.cli("save", body=SUMMARY)
        self.check(saved, "--claim", cwd=self.root, ok=False)
        self.assertFalse(Path(saved["file"]).with_suffix(".claimed").exists())

    def test_tampered_note_and_wrong_digest(self):
        saved = self.cli("save", body=SUMMARY)
        self.check({**saved, "sha256": "0"*64}, ok=False)
        note = Path(saved["file"])
        note.write_bytes(note.read_bytes().replace("测试".encode(), b"wrong"))
        self.check(saved, ok=False)
        self.cli("check", "--file", str(note), ok=False)

    def test_invalid_summary_and_outside_repo(self):
        for invalid in ("", SUMMARY.replace("只读检查，不推送", "  "), SUMMARY + "- 下一步　冲突",
                        "x" * 12001 + SUMMARY):
            self.cli("save", body=invalid, ok=False)
        self.cli("save", "--repo", "..", body=SUMMARY, ok=False)
        self.assertFalse(self.home.exists())

    def test_optional_active_skills_field_is_backward_compatible(self):
        body = SUMMARY + "- 已启用 Skills　magpie-handoff, local-dev-flow\n"
        saved = self.cli("save", body=body)
        self.assertEqual(body.strip(), self.check(saved)["summary"])
        self.cli("save", body=body + "- 已启用 Skills　ui-design-toolkit\n", ok=False)
        self.cli("save", body=SUMMARY + "- 已启用 Skills　　\n", ok=False)

    def test_blank_required_or_optional_field_is_rejected(self):
        self.cli("save", body=SUMMARY.replace("- 下一步　运行测试并检查当前目录", "- 下一步"), ok=False)
        self.cli("save", body=SUMMARY + "- 已启用 Skills\n", ok=False)

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_changed_git_status_prevents_claim(self):
        repo = self.project / "module"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        saved = self.cli("save", "--repo", "module", body=SUMMARY)
        self.assertIsNotNone(self.check(saved)["git"])
        (repo / "added.txt").write_text("new", encoding="utf8")
        self.check(saved, "--claim", ok=False)
        self.assertFalse(Path(saved["file"]).with_suffix(".claimed").exists())


if __name__ == "__main__":
    unittest.main()
