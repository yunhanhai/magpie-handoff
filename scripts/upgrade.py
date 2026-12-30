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
import subprocess
import tempfile
import time

_spec = importlib.util.spec_from_file_location("offline_checks", Path(__file__).with_name("verify.py"))
checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checks)

FILES = (".codex-plugin/plugin.json", "hooks/hooks.json", "hooks/handoff.py", "hooks/runtime.py",
         "skills/pirten-handoff/SKILL.md", "skills/pirten-handoff/agents/openai.yaml",
         "skills/pirten-handoff/scripts/mission.py", "skills/pirten-handoff/scripts/relay.py",
         "skills/pirten-handoff/scripts/diagnostics.py", "skills/pirten-handoff/scripts/coordinator.py")


def hashes(root):
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*")
              if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"}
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
                # The projection retains orphan turns even after their thread is removed.
                if row and row[:3] == ("Codex Desktop", "vscode", "magpie") and (
                        not row[3] or row[3].startswith(("pirten/", "pirten-fix/"))):
                    active.append(tid)
            return sorted(active)
    except sqlite3.Error as error:
        raise ValueError("无法核实桌面活动会话，保留当前安装") from error


def session_versions(plugin, home, sessions):
    """Read the recorded version, never infer it from the cache directory."""
    versions = dict.fromkeys(sessions or ())
    if not versions:
        return versions
    spec = importlib.util.spec_from_file_location("release_relay", plugin / "skills/pirten-handoff/scripts/relay.py")
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    with closing(sqlite3.connect((home/"state_5.sqlite").as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        if "cwd" not in {row[1] for row in db.execute("PRAGMA table_info(threads)")}:
            return versions
        for tid in versions:
            row = db.execute("SELECT cwd FROM threads WHERE id=?", (tid,)).fetchone()
            if not row or not row[0] or not Path(row[0]).is_dir() or not relay.ID.fullmatch(tid):
                continue
            cwd = relay.desktop_path(row[0])
            folder = relay.project_dir(home, cwd) / tid
            path = relay.counter_path(folder, home/"plugins/data/pirten-handoff-handoff-local", cwd)
            if not path.is_file():
                continue
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as counter:
                if counter.execute("SELECT 1 FROM sqlite_master WHERE name='hook_runs'").fetchone():
                    last = counter.execute("SELECT version FROM hook_runs ORDER BY last_utc DESC LIMIT 1").fetchone()
                    if last:
                        versions[tid] = last[0]
    return versions


def observe_hook(entry):
    """Read the active interpreter command line without invoking the installed script."""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    observer = Path(__file__).resolve().with_name("observe-hook.ps1")
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-File", str(observer), str(entry)],
                            capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError("未观察到当前桌面宿主执行对应版本的 Hook，保留当前安装")
    return json.loads(result.stdout)


def live_evidence(home, previous, maintenance, recorded):
    """Only the sole, current, unrecorded maintenance turn may use a live process observation."""
    if (not maintenance or maintenance != os.environ.get("CODEX_THREAD_ID")
            or recorded != {maintenance: None} or running_sessions(home) != [maintenance]):
        raise ValueError("实时核对仅适用于唯一活动且没有版本记录的当前维护会话")
    entry = previous / "hooks/handoff.py"
    if (entry.resolve(strict=True) != entry or release_check(previous) != previous.name):
        raise ValueError("已安装入口与审阅版本不符")
    with closing(sqlite3.connect((home/"thread_history_1.sqlite").as_uri()+"?mode=ro", uri=True)) as db:
        query = ("SELECT turn_id, started_at, status FROM thread_turns WHERE thread_id=? "
                 "ORDER BY rollout_ordinal DESC LIMIT 1")
        turn = db.execute(query, (maintenance,)).fetchone()
        observed = observe_hook(entry)
        if (not turn or turn[2] != "inProgress" or turn != db.execute(query, (maintenance,)).fetchone()
                or not turn[1] <= observed["started"] <= time.time() < observed["started"] + 60
                or running_sessions(home) != [maintenance]):
            raise ValueError("维护轮次已变化或进程证据过期")
    return dict(turn=turn[0], server=observed["server"], version=previous.name,
                entry_sha256=hashlib.sha256(entry.read_bytes()).hexdigest())


def stage(plugin, home, apply=False, maintenance=None, require_history=False, preview=None, observe_live=False):
    plugin = plugin.resolve(strict=True)
    contents = hashes(plugin)
    checks.preflight(plugin.parents[1])
    checks.check_policy(plugin / "skills/pirten-handoff/SKILL.md")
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
    result["digest"] = hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()
    if target.exists():
        if contents != hashes(target):
            raise ValueError("拒绝替换同版本已审阅内容，请使用新版本号")
        return dict(result, status="unchanged")
    result["active_sessions"] = running_sessions(home)
    result["runtime_versions"] = session_versions(plugin, home, result["active_sessions"])
    if observe_live:
        result["live_process"] = live_evidence(home, cache / versions[-1], maintenance, result["runtime_versions"])
    result["activation"] = "save_and_reload" if result["active_sessions"] else "review_then_verify"
    if not apply:
        return dict(result, status="preview")
    if maintenance and maintenance != os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("只能明确指定当前维护会话，不能排除其他会话")
    if require_history:
        if not preview or preview != dict(result, status="preview"):
            raise ValueError("需要与源码、安装基线和活动版本一致的 --preview-file")
        confirmed = result["runtime_versions"].get(maintenance) or result.get("live_process", {}).get("version")
        if maintenance and confirmed != versions[-1]:
            raise ValueError("当前维护会话版本未知或已落后，先停写并重载，或在全部任务结束后安装")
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
        if live != result["active_sessions"] or session_versions(plugin, home, live) != result["runtime_versions"]:
            raise ValueError("活动会话已变化，请重新预览")
        if set(versions) != {v.name for v in cache.iterdir() if re.fullmatch(r"\d+\.\d+\.\d+", v.name)}:
            raise ValueError("安装基线已变化，请重新预览")
        staged.rename(target)
    return dict(result, status="staged_review_required", reload_sessions=live or [],
                cross_turn="pending_natural_events")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preview-file", type=Path, help="应用前核实上一次预览 JSON")
    parser.add_argument("--maintenance-thread", help="已完成开发和备份、可在此轮结束后重载的当前维护会话")
    parser.add_argument("--observe-live", action="store_true", help="记录缺失时直接核对当前桌面宿主自然启动的 Hook 进程")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    preview = json.loads(args.preview_file.read_text(encoding="utf-8-sig")) if args.preview_file else None
    print(json.dumps(stage(root / "plugins/pirten-handoff",
                           Path(os.environ.get("CODEX_HOME") or Path.home()/".codex"), args.apply,
                           args.maintenance_thread, require_history=True, preview=preview, observe_live=args.observe_live),
                     ensure_ascii=False))
