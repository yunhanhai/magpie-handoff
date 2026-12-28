"""Inert negative examples only. Never run a model client, even to test rejection."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


upgrade = load(ROOT / "scripts/upgrade.py")
checks = upgrade.checks
diagnostics = load(ROOT / checks.SKILL / "scripts/diagnostics.py")


class OfflinePolicy(unittest.TestCase):
    def test_source_and_distribution_pass_before_discovery(self):
        checks.preflight(ROOT)
        release = upgrade.release_check(ROOT / checks.PLUGIN)
        self.assertTrue((ROOT/"README.md").read_text(encoding="utf8").splitlines()[0].endswith(release))
        self.assertEqual(set(upgrade.FILES),set(upgrade.hashes(ROOT/checks.PLUGIN)))

    def test_release_rejects_hook_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory)/"pirten-handoff"
            shutil.copytree(ROOT/checks.PLUGIN, plugin)
            path = plugin/"hooks/hooks.json"
            original = json.loads(path.read_bytes())
            original["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 60
            path.write_text(json.dumps(original),encoding="utf8")
            with self.assertRaisesRegex(ValueError, "Hook"):
                upgrade.release_check(plugin)

    def test_removed_or_weakened_policy_blocks_preview_and_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / checks.PLUGIN
            home = root / "home"
            cache = home / "plugins/cache/handoff-local/pirten-handoff"
            (cache / "0.6.1").mkdir(parents=True)
            shutil.copytree(ROOT / checks.PLUGIN, source)
            shutil.copyfile(ROOT / "AGENTS.md", root / "AGENTS.md")
            self.assertEqual("preview", upgrade.stage(source, home)["status"])
            for path in (root / "AGENTS.md", root / checks.SKILL / "SKILL.md"):
                original = path.read_text(encoding="utf-8")
                for changed in (original.replace("严禁", "允许"), original.replace(checks.POLICY, "")):
                    path.write_text(changed, encoding="utf-8")
                    for apply in (False, True):
                        with self.assertRaisesRegex(ValueError, "永久约束"):
                            upgrade.stage(source, home, apply)
                path.write_text(original, encoding="utf-8")
            self.assertEqual(["0.6.1"], [p.name for p in cache.iterdir()])

    def test_python_transport_detection_does_not_depend_on_prompt_words(self):
        for source in (
            'subprocess.run(["codex", "--no-daemon", "exec", prompt])',
            'subprocess.run(["node", "probe.js"])',
            'cmd = ["codex", "exec", prompt]\nsubprocess.run(cmd)',
            'import subprocess as sp\nsp.run(cmd)',
            'subprocess.run(cmd, shell=True)',
            'os.system(command)',
            'from urllib.request import urlopen',
            'import requests', 'import openai', 'import socket',
        ):
            for path in ("scripts/demo.py", "tests/test_demo.py"):
                with self.subTest(source=source, path=path), self.assertRaises(ValueError):
                    checks.check_source(Path(path), source)

    def test_shell_workflow_sdk_and_runnable_examples(self):
        for file, source in (
            ("demo.ps1", '& $codexExe --no-daemon `\n exec --json -- $prompt'),
            ("demo.sh", 'codex exec --ephemeral --json -- "$prompt"'),
            ("example.md", '~~~powershell\ncodex exec $prompt\n~~~'),
            ("example.md", '运行 `codex --no-daemon exec $prompt`'),
            ("demo.js", "await client.responses.create(data)"),
            ("demo.ts", "await fetch(endpoint, options)"),
            (".github/workflows/test.yml", "run: codex exec $PROMPT"),
            ("hooks.json", '{"command": "node client.js turn/start"}'),
        ):
            with self.subTest(file=file), self.assertRaises(ValueError):
                checks.check_source(Path(file), source)

    def test_no_live_client_or_network_even_with_dynamic_arguments(self):
        # Call the audit policy with synthetic events. No subprocess or socket call.
        for argv in (
            ["codex", "exec", "--ephemeral", "--json", "--", "只回复 OK，不要调用工具"],
            ["codex.exe", "--no-daemon", "exec", "Reply only with 7"],
            ["codex", "app-server", "--stdio"],
            ["python", "-c", "print(1)"], ["node", "run.js"], ["pwsh", "-File", "run.ps1"],
            [sys.executable, "-I", "-B", str(ROOT / "scripts/diagnose.py"), "--host", "codex"],
        ):
            for args in ((argv[0], argv), (None, subprocess.list2cmdline(argv))):
                with self.assertRaises(PermissionError):
                    checks.audit("subprocess.Popen", args)
        for event in ("socket.connect", "socket.getaddrinfo", "os.system", "os.spawn", "os.startfile"):
            with self.assertRaises(PermissionError):
                checks.audit(event, ())

    def test_offline_children_do_not_inherit_transport_or_external_git_configuration(self):
        if subprocess.Popen is checks.OfflineProcess or subprocess.Popen.__name__ == "OfflineProcess":
            self.assertEqual(os.devnull, os.environ["GIT_CONFIG_GLOBAL"])
            self.assertEqual("0", os.environ["GIT_TERMINAL_PROMPT"])
            self.assertFalse(any(k.startswith(("OPENAI_", "PIRTEN_", "MAGPIE_")) for k in os.environ))
        for suffix in (".pyw", ".pyi"):
            with self.assertRaises(ValueError):
                checks.check_source(Path("test" + suffix), "import socket")
        with self.assertRaises(PermissionError):
            checks.audit("subprocess.Popen", ("git", ["git","--no-optional-locks","-c","core.fsmonitor=false",
                                                       "-C","repo","fetch","remote"]))

    def test_only_read_only_host_methods_reach_the_wire(self):
        stream = io.BytesIO()
        for method in ("turn/start", "thread/start", "turn/steer", "other"):
            with self.assertRaises(ValueError):
                diagnostics.write_query(stream, method, 1, {})
        self.assertEqual(b"", stream.getvalue())
        for method, number in (("initialize", 1), ("initialized", None), ("hooks/list", 2)):
            diagnostics.write_query(stream, method, number, {})
        items = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(["initialize", "initialized", "hooks/list"], [item["method"] for item in items])
        self.assertNotIn("id", items[1])
        self.assertEqual(2, items[2]["id"])

    def test_children_are_wrapped_and_unreviewed_entry_points_refused(self):
        for path in checks.PYTHON_SCRIPTS:
            argv = [sys.executable, "-I", "-B", str(ROOT/path), "status"]
            child = checks.guarded_command(argv)
            self.assertEqual([*checks.CHILD_PREFIX, *argv[3:]], child)
            checks.audit("subprocess.Popen", (sys.executable, child))
            with self.assertRaises(PermissionError):
                checks.audit("subprocess.Popen", (sys.executable, child + ["--host", "codex"]))
        with self.assertRaises(PermissionError):
            checks.guarded_command([sys.executable, "-I", "-B", "unknown.py"])
        with self.assertRaises(ValueError):
            checks.check_source(Path("scripts/other.py"), "import runpy")

    def test_local_fixtures_and_handoff_text_are_data(self):
        for text in ("ping", "pong", "hello", "test", "只回复 OK", "Reply only with 7",
                     "Réponds uniquement par oui", "codex exec --ephemeral", "不要调用工具"):
            checks.check_source(Path("tests/sample.py"), f"fixture = {text!r}")
            line = [sys.executable, "-I", "-B", str(ROOT / checks.SKILL / "scripts/relay.py"),
                    "save", "--summary", text]
            checks.audit("subprocess.Popen", (sys.executable, line))
        checks.check_source(Path("help.ps1"), "codex --version\ncodex --help")
        checks.check_source(Path("tests/fixtures/log.json"), '{"ep": "/v1/responses", "prompt": "ping"}')
