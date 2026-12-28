"""Stage a new immutable version for an already enabled local Desktop plugin.

Does not remove existing versions, modify config, reload sessions, or approve hooks.
Run relay.py status --host PATH after reviewing all six hooks via /hooks.
"""
import argparse
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

_spec = importlib.util.spec_from_file_location("offline_checks", Path(__file__).with_name("verify.py"))
checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checks)

FILES = (".codex-plugin/plugin.json", "hooks/hooks.json", "hooks/handoff.py", "hooks/runtime.py",
         "skills/magpie-handoff/SKILL.md", "skills/magpie-handoff/agents/openai.yaml",
         "skills/magpie-handoff/scripts/mission.py", "skills/magpie-handoff/scripts/relay.py",
         "skills/magpie-handoff/scripts/diagnostics.py")


def hashes(root):
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if actual != set(FILES) or any((root / name).resolve() != root / name for name in FILES):
        raise ValueError("插件文件不完整、含额外文件或存在重定向")
    return {name:hashlib.sha256((root / name).read_bytes()).hexdigest() for name in FILES}


def release_check(plugin):
    manifest = json.loads((plugin / FILES[0]).read_bytes())
    version = manifest["version"]
    if manifest["name"] != "pirten-handoff" or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("版本或名称不符")
    hooks = json.loads((plugin / FILES[1]).read_bytes())["hooks"]
    events = {"UserPromptSubmit", "PostModelRequest", "PostToolUse", "SubagentStart", "SubagentStop", "Stop"}
    command = dict(type="command", command='python.exe -I -B "${PLUGIN_ROOT}/hooks/handoff.py"', timeout=5)
    if set(hooks) != events or any(value != [dict(hooks=[command])] for value in hooks.values()):
        raise ValueError("六项 Hook 的入口、参数或超时与审阅规范不符")
    return version


def running_sessions(home):
    """Only the newest turn counts. Orphaned earlier turns can remain inProgress."""
    history = home / "thread_history_1.sqlite"
    index = home / "state_5.sqlite"
    if not history.exists() and not index.exists():
        return None
    try:
        with closing(sqlite3.connect(history.as_uri()+"?mode=ro", uri=True, timeout=1)) as turns, \
                closing(sqlite3.connect(index.as_uri()+"?mode=ro", uri=True, timeout=1)) as threads:
            active = []
            for tid, in turns.execute("""
                    SELECT DISTINCT t.thread_id FROM thread_turns t WHERE t.status='inProgress'
                    AND NOT EXISTS (SELECT 1 FROM thread_turns n WHERE n.thread_id=t.thread_id
                                    AND n.rollout_ordinal>t.rollout_ordinal)"""):
                row = threads.execute("SELECT originator,source,model_provider,model FROM threads WHERE id=?",
                                      (tid,)).fetchone()
                if row and row[:3] == ("Codex Desktop", "vscode", "magpie") and (
                        not row[3] or row[3].startswith(("pirten/", "pirten-fix/"))):
                    active.append(tid)
            return sorted(active)
    except sqlite3.Error as error:
        raise ValueError("无法核实桌面活动会话，保留当前安装") from error


def stage(plugin, home, apply=False, maintenance=None, require_history=False):
    plugin = plugin.resolve(strict=True)
    contents = hashes(plugin)
    checks.preflight(plugin.parents[1])
    checks.check_policy(plugin / "skills/magpie-handoff/SKILL.md")
    version = release_check(plugin)
    cache = home.resolve() / "plugins/cache/handoff-local/pirten-handoff"
    if cache.resolve() != cache or not cache.is_dir():
        raise ValueError("仅支持已安装的本地市场插件")
    target = cache / version
    if target.resolve() != target:
        raise ValueError("禁止重定向安装位置")
    versions = sorted((v.name for v in cache.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+", v.name)),
                      key=lambda value:tuple(map(int, value.split("."))))
    if not versions or any(tuple(map(int,v.split("."))) > tuple(map(int,version.split("."))) for v in versions):
        raise ValueError("缺少安装基线或版本倒退")
    result = dict(version=version, previous=versions, files=len(contents), path=str(target))
    if target.exists():
        if contents != hashes(target):
            raise ValueError("拒绝替换同版本已审阅内容，请使用新版本号")
        return dict(result, status="unchanged")
    result["active_sessions"] = running_sessions(home)
    result["digest"] = hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()
    if not apply:
        return dict(result, status="preview")
    if maintenance and maintenance != os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("只能明确指定当前维护会话，不能排除其他会话")
    with tempfile.TemporaryDirectory(prefix=".pirten-", dir=cache.parent) as temp:
        staged = Path(temp).resolve() / version
        for name in FILES:
            (staged / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(plugin / name, staged / name)
        if hashes(staged) != contents or hashes(plugin) != contents:
            raise ValueError("升级期间源码变化")
        live = running_sessions(home)
        if require_history and live is None:
            raise ValueError("没有可核实的桌面轮次，保留当前安装")
        if set(live or ()) - {maintenance}:
            raise ValueError("仍有其他活动 Pirten 会话，请等任务结束后重新预览")
        if live != result["active_sessions"]:
            raise ValueError("活动会话已变化，请重新预览")
        if set(versions) != {v.name for v in cache.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+", v.name)}:
            raise ValueError("安装基线已变化，请重新预览")
        staged.rename(target)
    return dict(result, status="staged_review_required")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--maintenance-thread", help="已完成开发和备份、可在此轮结束后重载的当前维护会话")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    print(json.dumps(stage(root / "plugins/pirten-handoff",
                           Path(os.environ.get("CODEX_HOME") or Path.home()/".codex"), args.apply,
                           args.maintenance_thread, require_history=True),
                     ensure_ascii=False))
