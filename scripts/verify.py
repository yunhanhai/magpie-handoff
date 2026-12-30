"""Check the distribution and run the local suite without model transports."""
import ast
import hashlib
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = Path("plugins/pirten-handoff")
SKILL = PLUGIN / "skills/pirten-handoff"
# Pin the entire reviewed section, including prohibitions, not just a few keywords.
POLICY = "## 真实模型请求与测试约束（永久生效）"
POLICY_SHA256 = "353a27cf673197fe5f2790e170148af0399371f33e984af43bc3657220fba207"


def check_policy(path):
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if lines.count(POLICY) != 1 or next((s for s in lines if s.startswith("## ")), None) != POLICY:
        raise ValueError(f"{path} 缺少首节永久约束或存在重复")
    section = "\n".join(lines[lines.index(POLICY):]).split("\n## ", 1)[0].strip()
    if hashlib.sha256(section.encode()).hexdigest() != POLICY_SHA256:
        raise ValueError(f"{path} 永久约束与审阅版本不一致")


# Isolated child processes don't inherit Python audit hooks. Check their source
# too, including imports and process entry points, before loading any tests.
LOCAL_IMPORTS = set("""
__future__ argparse ast collections concurrent.futures contextlib datetime hashlib
importlib.util io json os pathlib queue re shutil sqlite3 subprocess sys tempfile
threading time typing unittest unittest.mock urllib.parse uuid
handoff mission relay runtime test_bounded test_handoff
""".split())
CHILD_CALLS = {
    Path("scripts/upgrade.py"): ("run", "[str(shell), '-NoProfile', '-NonInteractive', '-File', str(observer), str(entry)]"),
    SKILL / "scripts/diagnostics.py": ("Popen", "[str(exe), 'app-server', '--stdio']"),
    SKILL / "scripts/relay.py": ("run", "['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-C', str(directory), *args]"),
    Path("scripts/diagnose.py"): ("run", "[sys.executable, '-X', 'utf8', '-I', '-B', relay.__file__, 'status']"),
}


def local_test_command(arg):
    if not isinstance(arg, ast.List) or not arg.elts:
        return False
    if ast.unparse(arg.elts[0]) == "sys.executable":
        return any(ast.unparse(arg).startswith(prefix) for prefix in (
            "[sys.executable, '-X', 'utf8', '-I', '-B', ", "[sys.executable, '-I', '-B', "))
    values = [a.value if isinstance(a, ast.Constant) else None for a in arg.elts]
    return values[:3] == ["git", "init", "-q"] or (
        all(isinstance(a, str) for a in values) and subprocess.list2cmdline(values) == JUNCTION)


def check_python(path, source):
    tree = ast.parse(source, filename=str(path))
    # Resolve the initial argv of simple named commands. The audit hook checks
    # the actual expanded command at execution, including later modifications.
    assignments = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value if target.id not in assignments else None
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = {n.name for n in node.names} if isinstance(node, ast.Import) else {node.module}
            indirect = any(n.name in ("os", "subprocess") and n.asname for n in node.names)
            permitted = LOCAL_IMPORTS | ({"runpy"} if path == Path("scripts/verify.py") else set())
            if indirect or not modules <= permitted or (isinstance(node, ast.ImportFrom)
                                                            and node.module in ("os", "subprocess")):
                raise ValueError(f"{path}:{node.lineno} 需审查离线依赖 {modules}")
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func)
        if name in ("exec", "eval", "__import__") or name.startswith(("os.system", "os.spawn", "os.exec",
                                                                     "os.popen", "os.startfile")):
            raise ValueError(f"{path}:{node.lineno} 禁止未经审查的执行入口")
        if not name.startswith("subprocess.") or name == "subprocess.list2cmdline":
            continue
        if not node.args or any(kw.arg in ("shell", "executable", None) for kw in node.keywords):
            raise ValueError(f"{path}:{node.lineno} 禁止动态替换进程")
        arg = node.args[0]
        if isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add):
            arg = arg.left
        if isinstance(arg, ast.Name):
            arg = assignments.get(arg.id)
        if arg is None:
            allowed = False
        elif path.parts[0] == "tests" and name in ("subprocess.run", "subprocess.check_output"):
            allowed = local_test_command(arg)
        else:
            allowed = (name.split(".")[-1], ast.unparse(arg)) == CHILD_CALLS.get(path)
        if not allowed:
            raise ValueError(f"{path}:{node.lineno} 禁止未经审查的子进程")


# Also check runnable examples and non-Python automation, never user transcripts.
UNSAFE = re.compile(
    r"--ephemeral\b|\bcodex(?:\.exe|exe)?\b[^\n]*?\b(?:exec|e|app-server)\b|"
    r"\b(?:turn/start|thread/start|responses\.create|chat\.completions\.create)\b|"
    r"/v1/(?:responses|chat/completions)|\b(?:Invoke-RestMethod|Invoke-WebRequest|curl|fetch|axios|"
    r"OpenAI|Anthropic|generateContent|generateText|streamText)\b", re.I)
SCRIPTS = {".ps1", ".psm1", ".cmd", ".bat", ".sh", ".bash", ".js", ".cjs", ".mjs",
           ".ts", ".cts", ".mts", ".tsx", ".jsx", ".yml", ".yaml", ".json", ".md", ".toml"}
PYTHON = {".py", ".pyw", ".pyi"}


def check_source(path, source):
    if path.suffix.lower() in PYTHON:
        check_python(path, source)
        return
    if path.suffix.lower() == ".json" and "fixtures" in path.parts and path.parts[0] == "tests":
        return  # inert replay data may contain historical API paths and prompts
    if path.suffix.lower() == ".md":
        blocks = re.findall(r"^ *(?:~~~|```)[^\n]*\n(.*?)^ *(?:~~~|```)", source, re.M | re.S)
        inline = [s for s in re.findall(r"`([^`\n]+)`", source) if " " in s and s != "codex exec"]
        source = "\n".join(blocks + inline)
    if UNSAFE.search(re.sub(r"[`\\^]\s*\n", " ", source)):
        raise ValueError(f"{path} 含可能发送真实请求的命令，请使用离线验证")


def preflight(root):
    check_policy(root / "AGENTS.md")
    check_policy(root / SKILL / "SKILL.md")
    for base, dirs, files in os.walk(root):
        folder = Path(base)
        dirs[:] = [d for d in dirs if d not in (".git", ".local", "__pycache__", ".venv")
                   and (folder / d).resolve() == folder / d]
        for file in files:
            path = folder / file
            if path.suffix.lower() in SCRIPTS | PYTHON:
                check_source(path.relative_to(root), path.read_text(encoding="utf-8-sig"))


# subprocess.Popen emits a Windows command line or a POSIX argv list.
PYTHON_SCRIPTS = (Path("scripts/mission.py"), Path("scripts/diagnose.py"), PLUGIN / "hooks/handoff.py",
                  SKILL / "scripts/mission.py", SKILL / "scripts/relay.py")
PREFIXES = [subprocess.list2cmdline([sys.executable, *options, str(ROOT / script)])
            for options in (("-X", "utf8", "-I", "-B"), ("-I", "-B")) for script in PYTHON_SCRIPTS]
CHILD_PREFIX = [sys.executable, "-X", "utf8", "-I", "-B", str(Path(__file__).resolve()), "--child"]
WRAPPED = [subprocess.list2cmdline([*CHILD_PREFIX, str(ROOT / script)]) for script in PYTHON_SCRIPTS]
JUNCTION = subprocess.list2cmdline(["powershell", "-NoProfile", "-Command",
                                  "New-Item -ItemType Junction -Path $env:TEST_ALIAS -Target $env:TEST_PRIVATE"])


def audit(event, args):
    if event.startswith(("socket.", "os.exec", "os.spawn", "os.posix_spawn", "os.system", "os.startfile")):
        raise PermissionError(f"离线测试禁止 {event}")
    if event == "subprocess.Popen":
        exe, argv = args[:2]
        line = argv if isinstance(argv, str) else subprocess.list2cmdline(argv)
        local = any(line == p or line.startswith(p + " ") for p in WRAPPED + PREFIXES)
        if local and (exe is None or exe == sys.executable) and "--host" not in line:
            return
        if exe in (None, "git") and re.fullmatch(
                r'git (?:init -q [^\r\n]+|--no-optional-locks -c core\.fsmonitor=false -C [^\r\n]+ '
                r'status --porcelain=v2 --branch -z --untracked-files=normal)', line):
            return
        if exe in (None, "powershell") and line == JUNCTION:
            return
        raise PermissionError("离线测试禁止启动未审阅的进程")


def guarded_command(argv):
    if not isinstance(argv, (tuple, list)) or not argv or argv[0] != sys.executable:
        return argv
    for flags in (["-X", "utf8", "-I", "-B"], ["-I", "-B"]):
        pos = 1 + len(flags)
        if list(argv[1:pos]) == flags and len(argv) > pos and argv[pos] in [str(ROOT / p) for p in PYTHON_SCRIPTS]:
            return [*CHILD_PREFIX, *argv[pos:]]
    raise PermissionError("不允许未经审查的 Python 入口")


class OfflineProcess(subprocess.Popen):
    """Install the same audit policy inside isolated Python children, including nested CLI calls."""
    def __init__(self, args, *pargs, **kwargs):
        super().__init__(guarded_command(args), *pargs, **kwargs)


def run_suite():
    preflight(ROOT)
    base = Path(tempfile.gettempdir()).resolve()
    if any((p/".git").exists() for p in (base, *base.parents)):
        base = Path(os.environ.get("AGENT_SKILL_STATE_DIR") or base).resolve()
        if not base.is_dir() or any((p/".git").exists() for p in (base, *base.parents)):
            raise ValueError("请将 TMPDIR 指向工作区和 Git 仓库外的临时目录")
    with tempfile.TemporaryDirectory(prefix="magpie-offline-", dir=base) as directory:
        tempfile.tempdir = directory
        for name in ("USERPROFILE", "HOME", "TMPDIR", "TMP", "TEMP"):
            os.environ[name] = directory
        os.environ["CODEX_HOME"] = str(Path(directory)/".codex")
        for key in list(os.environ):
            if key.startswith(("GIT_", "OPENAI_", "ANTHROPIC_", "AZURE_OPENAI_", "PIRTEN_", "MAGPIE_")) or key in (
                    "CODEX_THREAD_ID", "AGENT_SKILL_STATE_DIR", "PLUGIN_DATA", "CODEX_API_KEY"):
                os.environ.pop(key)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_TERMINAL_PROMPT"] = "0"
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.testsRun and result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.addaudithook(audit)
    subprocess.Popen = OfflineProcess
    if sys.argv[1:2] == ["--child"]:
        if len(sys.argv) < 3 or sys.argv[2] not in [str(ROOT / p) for p in PYTHON_SCRIPTS]:
            raise PermissionError("未知离线入口")
        sys.argv = sys.argv[2:]
        runpy.run_path(sys.argv[0], run_name="__main__")
    else:
        raise SystemExit(run_suite())
