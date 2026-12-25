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

    def cli(self, *args, thread=None, cwd=None, body=None, ok=True):
        env = dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=thread or self.source)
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
        query = parse_qs(urlparse(saved["link"]).query)
        self.assertEqual([str(self.project)], query["path"])
        self.assertEqual([saved["prompt"]], query["prompt"])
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
