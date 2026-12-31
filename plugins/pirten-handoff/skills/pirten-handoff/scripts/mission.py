"""Bounded, evidence-driven multi-session mission controller.

The controller stores a small JSON state machine outside the project checkout.
It never creates chats or sends messages.  A Codex session reads the prompt
from ``next`` or ``reserve``, takes one task, performs the work, and records a
result with ``complete``.  This keeps long-running work resumable while making
the stopping conditions explicit.
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode
from uuid import uuid4


_spec = importlib.util.spec_from_file_location("pirten_coordinator", Path(__file__).with_name("coordinator.py"))
coord = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coord)


MISSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,63}")
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{1,95}")
ROUND_REFERENCE = re.compile(r"(?P<base>.+)@r(?P<round>[1-9][0-9]*)")
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
STATUSES = {"intake", "planned", "active", "paused", "completed", "stopped", "blocked"}
TASK_STATUSES = {"pending", "reserved", "in_progress", "completed", "blocked", "skipped", "waiting", "submitted", "deferred"}
RESERVATION_TTL_SECONDS = 15 * 60
SCOPES = ("production", "isolated", "test", "review")
OPEN_RESULT = re.compile(
    r"未(?:在(?:线|正式环境|生产环境))?(?:实测|复现|验证|验收|完成|覆盖)(?!任务的|任务时|项的|时的)|尚待(?:验证|验收|实测)|"
    r"仍待(?:验证|验收|实测)|仅(?:做了|有)?(?:隔离|模拟)(?:测试|验证|通过)|"
    r"仅(?:部分|完成部分)(?:通过|完成|验证|验收)|部分(?:完成|验收通过)|"
    r"\b(?:partial(?:ly completed)?|not (?:run|verified|tested)|still pending)\b", re.I)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _require_text(value, label, limit=20_000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label}必须是非空文本且不超过 {limit} 字符")
    return value.strip()


def _positive(value, label):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是正整数")
    if value < 1:
        raise ValueError(f"{label}必须是正整数")
    return value


def _nonnegative(value, label):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是非负整数")
    if value < 0:
        raise ValueError(f"{label}必须是非负整数")
    return value


def _home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()


def _state_root(home):
    """Reuse the configured handoff state directory without importing hooks."""
    configured = os.environ.get("AGENT_SKILL_STATE_DIR")
    if configured:
        root = Path(configured)
    else:
        root = None
        config = home / "config.toml"
        try:
            section = False
            for raw in config.read_text(encoding="utf-8-sig").splitlines():
                line = raw.split("#", 1)[0].strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line == "[shell_environment_policy.set]"
                    continue
                if section:
                    match = re.fullmatch(r"AGENT_SKILL_STATE_DIR\s*=\s*(['\"])(.*?)\1", line)
                    if match:
                        root = Path(match.group(2))
                        break
        except OSError:
            pass
        if root is None:
            root = home
    if not root.is_absolute():
        raise ValueError("任务状态目录必须是绝对路径")
    return root.resolve()


def _mission_dir(project, home=None):
    project = Path(project).resolve(strict=True)
    private = (_state_root(home or _home()) / "magpie-handoff").resolve()
    root = private / "missions"
    if root.resolve() != root:
        raise ValueError("任务状态子路径不能重定向")
    try:
        root.relative_to(project)
    except ValueError:
        pass
    else:
        raise ValueError("任务状态目录不能位于项目目录内")
    label = re.sub(r"[^\w.-]+", "-", project.name)[:32].strip(".-") or "project"
    bucket = root / f"{label}-{_digest(os.path.normcase(str(project)))}"
    if bucket.resolve() != bucket:
        raise ValueError("任务项目目录不能重定向")
    return bucket


def _path(project, mission_id, home=None):
    if not MISSION_ID.fullmatch(mission_id):
        raise ValueError("任务 ID 只能包含字母、数字、点、下划线和连字符")
    return _mission_dir(project, home) / f"{mission_id}.json"


@contextmanager
def _lock(path, timeout=10):
    """A portable lock file.  A stale lock expires after five minutes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {_now()}\n".encode("ascii"))
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 300:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("任务状态被其他会话占用")
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"任务不存在：{path}")
    if not isinstance(data, dict) or data.get("schema") not in ((2, 3, 4) if "coordination" in data else (1,)):
        raise ValueError("任务状态格式不受支持")
    if "coordination" in data and (not data.get("tasks") or data["tasks"][0]["id"] != "lead"
            or path.stem != data["id"] or not path.parent.name.endswith(
                "-" + _digest(os.path.normcase(data["project"])))):
        raise ValueError("主任务与编排路径不符")
    return _normalise_state(data)


def _normalise_state(state):
    """Fill fields introduced after the first on-disk format."""
    state.setdefault("constraints", [])
    state.setdefault("skills", [])
    state.setdefault("stop_conditions", [])
    state.setdefault("max_attempts", 2)
    state.setdefault("dispatch_count", 0)
    state.setdefault("failure_count", 0)
    state.setdefault("events", [])
    for task in state.get("tasks", []):
        task.setdefault("skills", list(state.get("skills", [])))
        task.setdefault("reservation", None)
        task.setdefault("reserved_at", None)
        task.setdefault("attempts", 0)
    return state


def _write(path, data):
    if "coordination" in data:
        data["schema"] = 4 if (data["schema"] == 4 or any(t.get("watch") for t in data["tasks"])) else 3
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = _now()
    raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
        stream.write(raw)
        temp = Path(stream.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _event(state, kind, **fields):
    event = {"at": _now(), "kind": kind}
    event.update(fields)
    state.setdefault("events", []).append(event)
    state["events"] = state["events"][-200:]


def _load_tasks(path, coordinated=False):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"任务计划无法读取：{error}")
    return _validate_tasks(data, coordinated)


def _watch_names(names):
    if (not isinstance(names, list) or not names or len(names) > 128 or
            any(not isinstance(s, str) or not s or ":" in s or "\\" in s or "\x00" in s
                or Path(s).anchor or any(p.casefold() in ("", ".", "..", ".git") or p.endswith((" ", "."))
                                        for p in s.split("/")) for s in names)
            or len({os.path.normcase(s) for s in names}) != len(names)):
        raise ValueError("watch 需要 1 到 128 个项目内无重复的相对文件路径，以 / 分隔")
    return names


def _fingerprint(project, task):
    """Opt-in, content-based evidence. Never follow a symlink or persist file contents."""
    root = Path(project).resolve(strict=True)
    result = {}
    for name in _watch_names(task["watch"]):
        path = root / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("验收文件缺失、类型无效或存在重定向")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("验收期间文件发生变化")
        result[name] = digest.hexdigest()
    return result


def _verify_files(project, task):
    if task.get("watch") and task.get("verified_files") != _fingerprint(project, task):
        raise ValueError(f"任务 {task['id']} 的验收文件已变化，请退回重验")


def _check_reader(state, task):
    assignment = task.get("assignment", {})
    if not assignment.get("read_only"):
        return
    if any(t["status"] == "blocked" for t in state["tasks"]):
        raise ValueError("并行审查出现阻塞，请先停写并交回剩余分支")
    if (assignment["files"] != _fingerprint(state["project"], task)
            or assignment["git"] != _relay().snapshot(Path(state["project"]))):
        raise ValueError("只读审查期间项目已变化，请停止并交回")


def _validate_tasks(data, coordinated=False):
    if not isinstance(data, list) or not data:
        raise ValueError("任务计划必须是非空数组")
    result = []
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 个任务必须是对象")
        base = item.get("id") or f"task-{index}"
        if not TASK_ID.fullmatch(str(base)):
            raise ValueError(f"任务 ID 无效：{base}")
        title = _require_text(item.get("title"), f"任务 {base} 的标题", 500)
        acceptance = item.get("acceptance")
        if not isinstance(acceptance, list) or not acceptance or any(
                not isinstance(value, str) or not value.strip() for value in acceptance):
            raise ValueError(f"任务 {base} 必须有非空 acceptance 数组")
        repeat = _positive(item.get("repeat", 1), f"任务 {base} 的 repeat")
        depends = item.get("depends_on", [])
        if not isinstance(depends, list) or any(not isinstance(value, str) or not value.strip() for value in depends):
            raise ValueError(f"任务 {base} 的 depends_on 必须是字符串数组")
        skills = item.get("skills", [])
        if not isinstance(skills, list) or any(not isinstance(value, str) or not value.strip() for value in skills):
            raise ValueError(f"任务 {base} 的 skills 必须是字符串数组")
        result.append({
            "id": str(base),
            **({"requirements": item.get("requirements")} if coordinated else {}),
            **({"watch": _watch_names(item["watch"])} if coordinated and "watch" in item else {}),
            **({"executor": item["executor"]} if coordinated and "executor" in item else {}),
            "title": title,
            "acceptance": [value.strip() for value in acceptance],
            "repeat": repeat,
            "depends_on": [value.strip() for value in depends],
            "risk": str(item.get("risk", "")).strip(),
            "skills": [value.strip() for value in skills],
        })
    return result


def _expand(tasks):
    base_ids = {item["id"] for item in tasks}
    repeats = {item["id"]: item["repeat"] for item in tasks}
    if len(base_ids) != len(tasks):
        raise ValueError("任务 ID 不能重复")
    for item in tasks:
        for dependency in item["depends_on"]:
            dependency_base, explicit_round = _dependency_reference(dependency, base_ids)
            if dependency_base not in base_ids:
                raise ValueError(f"任务 {item['id']} 依赖不存在：{dependency}")
            if explicit_round is not None and explicit_round > repeats[dependency_base]:
                raise ValueError(f"任务 {item['id']} 依赖的轮次不存在：{dependency}")
    result = []
    for item in tasks:
        for round_no in range(1, item["repeat"] + 1):
            task_id = f"{item['id']}@r{round_no}" if item["repeat"] > 1 else item["id"]
            dependencies = []
            for dependency in item["depends_on"]:
                dependency_base, explicit_round = _dependency_reference(dependency, base_ids)
                target_round = explicit_round or min(round_no, repeats[dependency_base])
                dependencies.append(
                    f"{dependency_base}@r{target_round}" if repeats[dependency_base] > 1 else dependency_base
                )
            if round_no > 1:
                dependencies.append(f"{item['id']}@r{round_no - 1}")
            result.append({
                "id": task_id,
                **({"requirements": list(item["requirements"])} if "requirements" in item else {}),
                **({"watch": item["watch"]} if "watch" in item else {}),
                **({"executor": item["executor"]} if "executor" in item else {}),
                "base_id": item["id"],
                "round": round_no,
                "title": item["title"],
                "acceptance": list(item["acceptance"]),
                "depends_on": dependencies,
                "risk": item["risk"],
                "skills": item["skills"],
                "status": "pending",
                "attempts": 0,
                "owner_session": None,
                "started_at": None,
                "completed_at": None,
                "result": None,
                "reservation": None,
                "reserved_at": None,
            })
    _validate_graph(result)
    return result


def _validate_graph(result):
    tasks = {item["id"]: item for item in result}
    if len(tasks) != len(result):
        raise ValueError("展开后的任务 ID 不能重复")
    for item in result:
        if any(dep not in tasks for dep in item["depends_on"]):
            raise ValueError(f"任务 {item['id']} 依赖的轮次不存在")
    coord.graph_depths({key: item["depends_on"] for key, item in tasks.items()})


def _dependency_reference(value, base_ids):
    """Return a dependency's base ID and optional explicit round.

    An exact base ID wins over the ``@rN`` round syntax so task IDs containing
    the literal text ``@r`` remain usable as dependencies.
    """
    if value in base_ids:
        return value, None
    match = ROUND_REFERENCE.fullmatch(value)
    if match and match.group("base") in base_ids:
        return match.group("base"), int(match.group("round"))
    return value, None


def _find(state, task_id):
    for task in state["tasks"]:
        if task["id"] == task_id:
            return task
    raise ValueError(f"任务不存在：{task_id}")


def _ready(state, task):
    return coord.dependencies(state).get(task["id"]) == []


def _next_task(state):
    return next((_find(state, key) for key, deps in coord.dependencies(state).items() if not deps), None)


def _reservation_expired(task):
    value = task.get("reserved_at")
    if not value:
        return False
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return True
    return (datetime.now(timezone.utc) - when).total_seconds() > RESERVATION_TTL_SECONDS


def _clear_expired_reservations(state):
    if "coordination" in state:
        # An unknown creation result is not permission to send a second time.
        return 0
    changed = 0
    for task in state.get("tasks", []):
        if task.get("status") == "reserved" and _reservation_expired(task):
            task.update(status="pending", reservation=None, reserved_at=None)
            _event(state, "reservation_expired", task=task["id"])
            changed += 1
    return changed


def _dispatch_blocker(state, exclude_reserved=None):
    """A reservation occupies the same serial slot as an executing task."""
    if state["status"] in ("paused", "stopped", "blocked", "completed"):
        return state["status"]
    if not state["tasks"]:
        return "unplanned"
    if any(t["status"] == "blocked" for t in state["tasks"]):
        return "blocked"
    if any(t.get("pending_handoff") for t in state["tasks"]):
        return "handoff_pending"
    if "coordination" in state:
        return "coordinated"
    if any(t["status"] == "in_progress" or
           (t["status"] == "reserved" and t["id"] != exclude_reserved)
           for t in state["tasks"]):
        return "busy"
    if state["session_count"] >= state["max_sessions"]:
        return "max_sessions"
    return None


def _require_dispatch(state, exclude_reserved=None):
    blocker = _dispatch_blocker(state, exclude_reserved)
    if blocker:
        messages = {
            "coordinated": "请按 coordination 阶段和执行者使用主任务命令，不得直接认领",
            "unplanned": "尚未编排任务，请先执行 plan",
            "handoff_pending": "执行中任务正在移交，核对交接回执后使用 resume",
            "busy": "已有预留或执行中的任务，请先核对 status --verbose",
            "max_sessions": "已达到 max_sessions，不能继续派发，请人工复核",
        }
        raise ValueError(messages.get(blocker, f"任务当前状态为 {blocker}，不能继续派发"))


def _public_task(task):
    result = dict(task)
    result.pop("owner_session", None)
    result.pop("reservation", None)
    return result


def _requirements(state):
    return [line.strip() for line in state.get("requirements", "").splitlines() if line.strip()]


def _track_source(state, session, include_interrupted=False):
    """Anchor only a real, active Desktop turn. Standalone missions have no Desktop dependency."""
    existing = state.get("sources", {}).get(session)
    if existing and not include_interrupted:
        return
    path = _home()/"thread_history_1.sqlite"
    if not path.exists() or session != os.environ.get("CODEX_THREAD_ID"):
        return
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='thread_turns'").fetchone():
            return
        row = db.execute("SELECT turn_id,status,rollout_ordinal FROM thread_turns WHERE thread_id=? "
                         "ORDER BY rollout_ordinal DESC LIMIT 1", (session,)).fetchone()
        if not row or row[1] != "inProgress":
            return
        anchor = existing or dict(turn=row[0], start=row[2])
        # A model switch may start a replacement turn with no composer item.
        # Enrol only contiguous interrupted predecessors, never completed history.
        if include_interrupted or not db.execute(
                "SELECT 1 FROM thread_items WHERE thread_id=? AND item_type='userMessage' "
                "AND rollout_ordinal>=? LIMIT 1", (session, anchor["start"])).fetchone():
            for previous, status, ordinal in db.execute(
                    "SELECT turn_id,status,rollout_ordinal FROM thread_turns WHERE thread_id=? "
                    "AND rollout_ordinal<? ORDER BY rollout_ordinal DESC", (session, anchor["start"])):
                if status != "interrupted":
                    break
                anchor["start"] = ordinal
                anchor.setdefault("interrupted", []).append(previous)
        state.setdefault("sources", {})[session] = anchor


def _track_handoff(state, args):
    """Recover an unlinked ordinary intake only from the verified Desktop parent."""
    if ("coordination" in state or state.get("source_map") or _source_lines(state)
            or set(state["sources"]) != {args.session} or state["id"] != args.id
            or not Path(state["project"]).samefile(args.project)):
        raise ValueError("只适用于尚无用户来源的普通交接首轮，已有来源请直接复核")
    verified = _relay().delegation(_home(), Path.cwd(), args.session, args.include_handoff,
                                   intake_project=args.project)
    intake = (verified or {}).get("intake", {})
    if not intake or intake["id"] != args.id:
        raise ValueError("请核对原任务编号、来源项目、派发和接手回执")
    source, parent = intake["source"], intake["turn"]
    with _turn_history() as db:
        db.execute("BEGIN")
        latest = ("SELECT turn_id,status,rollout_ordinal FROM thread_turns WHERE thread_id=? "
                  "ORDER BY rollout_ordinal DESC LIMIT 1")
        target = db.execute(latest, (args.session,)).fetchone()
        origin = db.execute(latest, (source,)).fetchone()
        if (not target or target[:2] != (verified["delegated_turn"], "inProgress")
                or target[0] != state["sources"][args.session]["turn"]
                or not origin or origin[:2] != (parent, "completed")):
            raise ValueError("来源须已完成且未开始新轮次，接手首轮须仍在执行")
        rows = db.execute("SELECT item_id,item_json FROM thread_items WHERE thread_id=? AND turn_id=? "
                          "AND item_type='userMessage' AND rollout_ordinal>=?", (source, parent, origin[2])).fetchall()
    content = json.loads(rows[0][1])["content"] if len(rows) == 1 else []
    if (len(content) != 1 or not isinstance(content[0].get("text"), str)
            or hashlib.sha256(content[0]["text"].strip().encode()).hexdigest() != intake["sha256"]):
        raise ValueError("原始用户输入不唯一或与登记指纹不符，请人工核对")
    state["sources"][source] = dict(turn=parent, start=origin[2], closed=[rows[0][0]])
    _event(state, "handoff_source_enrolled", session=args.session, source=source, turn=parent)


def _source_lines(state):
    """Read only user items from the enrolled turns. Persist references and hashes, never their text."""
    lines = []
    path = _home()/"thread_history_1.sqlite"
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        for session, anchor in state["sources"].items():
            rows = db.execute("SELECT item_id,turn_id,item_json FROM thread_items WHERE thread_id=? "
                              "AND item_type='userMessage' AND rollout_ordinal>=? ORDER BY rollout_ordinal",
                              (session, anchor["start"]))
            for item, turn, raw in rows:
                if "closed" in anchor and item not in anchor["closed"]:
                    continue
                for block, content in enumerate(json.loads(raw)["content"], 1):
                    parts = content.get("text", "").splitlines() or [json.dumps(content, sort_keys=True)]
                    for number, text in enumerate(parts, 1):
                        if text.strip():
                            key = f"{session}/{item}/{block}/{number}"
                            lines.append(dict(key=key, turn=turn, sha256=hashlib.sha256(text.encode()).hexdigest()))
    return lines


def _close_source(state, session):
    # Freeze the enrolled input at relinquishment, including any as-yet unreviewed lines.
    if session in state.get("sources", {}):
        state["sources"][session]["closed"] = sorted({
            v["key"].split("/")[1] for v in _source_lines(state) if v["key"].startswith(session + "/")})


def _review(state):
    if not state.get("sources"):
        return dict(mode="standalone", pending=[], revision=None)
    lines = _source_lines(state)
    known = state.get("source_map", {})
    pending = [line for line in lines if known.get(line["key"], {}).get("sha256") != line["sha256"]]
    removed = sorted(set(known) - {line["key"] for line in lines})
    snapshot = [lines, known, state["requirements"], state["tasks"], state["constraints"], state["stop_conditions"]]
    revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    mapped = {i for item in known.values() for i in item["requirements"]}
    unmapped = sorted(set(range(1, len(_requirements(state))+1)) - mapped)
    return dict(mode="desktop", pending=pending, removed=removed, count=len(lines), revision=revision,
                unmapped=unmapped, interrupted=[turn for source in state["sources"].values()
                                               for turn in source.get("interrupted", [])])


def reconcile(args):
    """Apply source mappings, explicit branch corrections and additions in one transaction."""
    path = _path(args.project, args.id)
    with _lock(path):
        state = _read(path)
        task = _find(state, args.task)
        parked = ("coordination" in state and task["id"] == "lead" and task["status"] == "waiting"
                  and any(t["status"] == "reserved" for t in state["tasks"])
                  and not any(t["status"] in ("in_progress", "blocked") for t in state["tasks"][1:]))
        if (state["status"] != "active" or (task["status"] != "in_progress" and not parked)
                or task["owner_session"] != args.session or task.get("pending_handoff")):
            raise ValueError("只允许正在执行的任务持有者复核来源")
        enrolled = args.session in state.get("sources", {})
        include = getattr(args, "include_interrupted", False)
        handoff = getattr(args, "include_handoff", None)
        if handoff and (include or args.review_file or not enrolled or not handoff.is_absolute()
                        or args.session != os.environ.get("CODEX_THREAD_ID")):
            raise ValueError("须由已登记的接手会话单独提供当前首轮记录绝对路径，再逐行复核")
        if include and (args.review_file or args.session != os.environ.get("CODEX_THREAD_ID")):
            raise ValueError("须由当前会话先单独纳入连续中断轮，再逐行复核")
        _track_source(state, args.session, include)
        if handoff:
            _track_handoff(state, args)
        review = _review(state)
        if review["mode"] != "desktop":
            raise ValueError("没有当前会话可核实的来源记录")
        if not args.review_file:
            if not enrolled or include or handoff:
                _write(path, state)
            return review
        data = json.loads(args.review_file.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("revision") != review["revision"] or review["removed"]:
            raise ValueError("原始输入或计划已变化，请重新核对来源")
        previous = len(_requirements(state))
        if parked:
            if not review["pending"]:
                raise ValueError("暂无新输入，不能借复核撤销派发")
            withdrawn, assignment = coord.withdraw_pending(state, task)
            _event(state, "assignment_withdrawn", task=withdrawn, session=args.session, assignment=assignment)
        covered = set(range(1, previous+1)) - set(_coverage(state)["missing_requirements"])
        new_tasks = {}
        coordinated = "coordination" in state
        planning = coordinated and coord.phase(state) == "analysis"
        if coordinated:
            if task.get("assignment", {}).get("read_only") and (
                    data.get("append") or data.get("new_tasks") or data.get("changes")):
                raise ValueError("只读审查不得调整计划，请停写交回")
            if task["id"] != "lead" and not coord.local(task) and (
                    data.get("new_tasks") or any(row["task"] != task["id"] for row in data.get("append", []))):
                raise ValueError("独立执行方只能追加本项验收。跨分支调整请先停止写入，用 release 交回主会话")
            reasons = {}
            for entry in data.get("append", []):
                if "reopen" not in entry:
                    continue
                target = _find(state, entry["task"])
                if (task["id"] != "lead" or target is task or target["status"] not in ("submitted", "completed")):
                    raise ValueError("只有主会话可在新增要求时明确退回已回传或已验收的分支")
                reason = _require_text(entry["reopen"], "返工依据", 2000)
                if len(coord.normalized(reason)) < 6:
                    raise ValueError("请说明新增要求影响原结论的依据")
                reasons.setdefault(target["id"], []).append(reason)
            if reasons:
                merged = {key: "；".join(dict.fromkeys(values)) for key, values in reasons.items()}
                affected = coord.reopen_branches(state, merged)
                for key, reason in merged.items():
                    _event(state, "reopened", session=args.session, task=key, affected=affected, reason=reason)
        for addition in data.get("new_tasks", []):
            after = addition["after"]
            if coordinated and after is None:
                deps = []
            elif coordinated and isinstance(after, list):
                if not after or not all(isinstance(d, str) for d in after) or len(set(after)) != len(after):
                    raise ValueError("多个前置任务须用非空、无重复的编号数组，无依赖请明确用 null")
                deps = list(after)
            else:
                deps = [after]
            parents = [_find(state, dep) for dep in deps]
            if coordinated and (planning or "lead" in deps):
                raise ValueError("分析阶段请追加到 lead，发布后仅可依赖执行任务")
            name = addition["id"]
            allowed = ("completed", "in_progress", "pending", "submitted", "deferred")
            if (not TASK_ID.fullmatch(name) or any(t["id"] == name for t in state["tasks"])
                    or any(name in row["replace"] for row in state.get("coordination", {}).get("replacements", []))
                    or any(parent["status"] not in allowed for parent in parents)):
                raise ValueError("新增任务编号或前置任务无效")
            criteria = [row["text"] for row in data.get("append", []) if row["task"] == name]
            new_task = _expand(_validate_tasks([dict(id=name, title=addition["title"], acceptance=criteria)]))[0]
            new_task["depends_on"] = deps
            if coordinated:
                new_task["requirements"] = []
                new_task["executor"] = coord.executor(state, addition)
                if "watch" in addition:
                    new_task["watch"] = _watch_names(addition["watch"])
            new_tasks[name] = new_task
            position = max((state["tasks"].index(p)+1 for p in parents), default=len(state["tasks"]))
            state["tasks"].insert(position, new_task)
        if "changes" in data:
            if not coordinated or task["id"] != "lead" or planning:
                raise ValueError("只有已发布计划的主会话可随输入调整任务")
            _apply_changes(state, args.session, data["changes"], "根据已复核的新增输入调整执行计划")
        if (not coordinated and new_tasks and state["session_count"] +
                sum(t["status"] == "pending" for t in state["tasks"]) > state["max_sessions"]):
            raise ValueError("新增任务超出预算，请将关联验收追加到现有任务")
        for addition in data.get("append", []):
            target = _find(state, addition["task"])
            text = _require_text(addition["text"], "新增需求", 2000)
            if coordinated and coord.mode(state) == "analysis-only" and _scope(text) not in (None, "review"):
                raise ValueError("仅分析任务不能追加实施范围的验收")
            writable = target["status"] in ("pending", "in_progress") or (
                coordinated and task["id"] == "lead" and target["status"] == "deferred")
            if (not writable or len(text.splitlines()) != 1
                    or text in _requirements(state)):
                raise ValueError("每条新增要求必须独立且指向未完成任务")
            state["requirements"] = _require_text(state["requirements"]+"\n"+text, "requirements")
            if coordinated and not planning:
                if target["id"] == "lead":
                    raise ValueError("计划发布后新增要求须指定未完成的执行任务或 new_tasks")
                target["requirements"].append(len(_requirements(state)))
                state["tasks"][0]["acceptance"].append(text)
            if target["id"] not in new_tasks:
                target["acceptance"].append(text)
        labels = _requirements(state)
        pending = {line["key"]:line for line in review["pending"]}
        if not pending or set(data.get("items", {})) != set(pending):
            raise ValueError("须逐行核对新增和变化的用户输入，不得遗漏或重复提交")
        mapped = set()
        for key, line in pending.items():
            item = data["items"][key]
            ids = item.get("requirements", [])
            if (not isinstance(ids, list) or any(type(n) != int or not 1 <= n <= len(labels) for n in ids)
                    or len(ids) != len(set(ids)) or bool(ids) == bool(item.get("context"))):
                raise ValueError("每行须映射有效需求编号或明确说明为何只作背景")
            entry = dict(sha256=line["sha256"], requirements=ids)
            if not ids:
                entry["context"] = _require_text(item["context"], "背景说明", 300)
            elif set(ids) <= covered:
                if not item.get("reference"):
                    raise ValueError("新增输入仅指向已验收项。新要求用 append，原要求回溯用 reference 说明依据")
                entry["reference"] = _require_text(item["reference"], "历史对应依据", 300)
            if "waiver" in item:
                if len(ids) != 1:
                    raise ValueError("每个明确豁免只能对应一项需求")
                entry["waiver"] = _require_text(item["waiver"], "用户明确允许跳过的依据", 500)
            mapped.update(ids)
            state.setdefault("source_map", {})[key] = entry
        if set(range(previous+1, len(labels)+1)) - mapped:
            raise ValueError("新增需求缺少来源")
        if not any(row["requirements"] for row in state["source_map"].values()):
            raise ValueError("不能把全部原始输入标为背景")
        if coordinated:
            coord.check_budget(state)
        _event(state, "reconciled", session=args.session, added=len(labels)-previous, lines=len(pending),
               new_tasks=list(new_tasks))
        _write(path, state)
        return dict(ok=True, review=_review(state), requirements_count=len(labels))


def _scope(text):
    match = re.match(r"^\[([a-zA-Z]+)\]", text)
    if match and match[1].lower() in SCOPES:
        return match[1].lower()
    # An explicit target can be inferred at the start of a criterion. A later
    # mention can describe a negative test, e.g. "禁止用隔离结果替代正式实测".
    if re.match(r"^(?:[-*\d.、)\s]*)(?:必须|需要|在|进行|完成|通过|要求)*"
                r"(?:(?:正式|生产|线上)(?:环境)?(?:实际)?(?:实测|验收|验证)|production (?:test|verification)\b)", text, re.I):
        return "production"
    return None


def _indices(item, key, labels, implicit=False):
    values = item.get(key)
    if values is None:
        return {1} if implicit and len(labels) == 1 else set()
    if any(i > len(labels) for i in values):
        raise ValueError(f"{key} 超出 1 至 {len(labels)} 的编号范围")
    return set(values)


def _coverage(state, current=None, evidence=()):
    """Only final, passed evidence counts. Requeued attempts and checkpoints never close a gap."""
    requirements = _requirements(state)
    missing = set(range(1, len(requirements) + 1))
    gaps = {}
    waived, not_run, failed = set(), set(), set()
    for task in state["tasks"]:
        labels = task["acceptance"]
        proofs = evidence if task is current else (
            (task.get("result") or {}).get("evidence", []) if task["status"] in ("completed", "blocked", "deferred") else [])
        needed = set(range(1, len(labels) + 1))
        for proof in proofs:
            if proof["status"] in ("not_run", "failed"):
                (not_run if proof["status"] == "not_run" else failed).update(proof.get("requirements", []))
                continue
            if task is not current and task["status"] != "completed":
                continue
            if proof["status"] == "waived":
                source = state.get("source_map", {}).get(proof["source"], {})
                if (not source.get("waiver") or source["requirements"] != proof.get("requirements")
                        or len(proof.get("covers", [])) != 1):
                    raise ValueError("跳过需要逐项明确的用户豁免来源")
                waived.update(proof["requirements"])
            for key, items, pending in (("covers", labels, needed), ("requirements", requirements, missing)):
                implicit = key == "covers" or (len(items) == 1 and (not _scope(items[0]) or len(state["tasks"]) == 1))
                for index in _indices(proof, key, items, implicit):
                    scope = _scope(items[index - 1])
                    if not scope or proof.get("scope") == scope:
                        pending.discard(index)
                    elif task is current and key in proof:
                        raise ValueError(f"{key} 第 {index} 项需要 scope={scope} 的证据")
        if needed:
            gaps[task["id"]] = sorted(needed)
    resolved = bool(state["tasks"]) and not gaps and not missing
    return dict(missing_acceptance=gaps, missing_requirements=sorted(missing),
                waived=sorted(waived), not_run=sorted(not_run), failed=sorted(failed),
                requirements_count=len(requirements), resolved=resolved, complete=resolved and not waived)


def _verify_finish(state, task, summary, evidence, confirmation=None):
    coverage = _coverage(state, task, evidence)
    gaps = coverage["missing_acceptance"]
    final = all(t is task or t["status"] in ("completed", "skipped") for t in state["tasks"])
    issues = []
    if state.get("sources"):
        review = _review(state)
        if review["pending"] or review["removed"] or not review["count"]:
            issues.append("原始输入尚未逐行复核，请用 reconcile 对照原话并合并追加要求")
        if final and confirmation != review["revision"]:
            issues.append("交付前须复核 status --verbose 原始要求与证据，并传 --confirm-review 当前 revision")
        if final and review["unmapped"]:
            issues.append(f"原始需求缺少来源映射 {review['unmapped']}")
        values = {re.sub(r"\s+", "", proof["value"]).lower()
                  for other in state["tasks"] if other["status"] == "completed"
                  for proof in other.get("result", {}).get("evidence", [])}
        for proof in evidence:
            value = re.sub(r"\s+", "", proof["value"]).lower()
            if (len(proof.get("covers", [])) > 1 or len(proof.get("requirements", [])) > 1
                    or value in values or len(value) < 6 or not proof.get("scope")):
                issues.append("逐项提供不同的具体证据和 scope，禁止一条结论抵扣多项")
                break
            values.add(value)
    if task["id"] in gaps:
        issues.append(f"缺少本任务验收证据 covers={gaps[task['id']]}")
    if final and coverage["missing_requirements"]:
        issues.append(f"缺少原始需求证据 requirements={coverage['missing_requirements']}")
    if final and any(key != task["id"] for key in gaps):
        issues.append(f"其他任务仍有验收缺口 {gaps}")
    # Catch an explicit partial verdict even when a legacy plan combined several
    # criteria in one string. Never infer completion from affirmative wording.
    verdict = re.sub(r"(?:没有|无)(?:未完成|未验证|未覆盖)项|(?:未完成|未验证|未覆盖)项[为：: ]*(?:无|0|零)", "", summary)
    if OPEN_RESULT.search(verdict) or any(OPEN_RESULT.search(e["value"]) for e in evidence):
        issues.append("摘要或证据含未完成或部分验收结论")
    if issues:
        raise ValueError("；".join(issues) + "。保留当前任务，新进展用 checkpoint，确实受阻时如实记录 failed/not_run")


def _evidence(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError(f"evidence 必须是 JSON 数组：{error}")
    if not isinstance(value, list) or not value:
        raise ValueError("evidence 必须是非空数组")
    checked = []
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条 evidence 必须是对象")
        status = item.get("status")
        if status not in ("passed", "failed", "not_run", "waived"):
            raise ValueError(f"第 {index} 条 evidence 的 status 无效")
        checked.append({
            "kind": _require_text(item.get("kind"), f"第 {index} 条 evidence 的 kind", 100),
            "value": _require_text(item.get("value"), f"第 {index} 条 evidence 的 value", 4000),
            "status": status,
        })
        if status == "waived":
            checked[-1]["source"] = _require_text(item.get("source"), "用户明确豁免的来源", 300)
        if "scope" in item:
            if item["scope"] not in SCOPES:
                raise ValueError(f"第 {index} 条 evidence 的 scope 无效")
            checked[-1]["scope"] = item["scope"]
        for key in ("covers", "requirements"):
            if key not in item:
                continue
            indices = item[key]
            if (not isinstance(indices, list) or not indices
                    or any(type(n) is not int or n < 1 for n in indices) or len(set(indices)) != len(indices)):
                raise ValueError(f"第 {index} 条 evidence 的 {key} 必须是不重复的正整数数组")
            checked[-1][key] = indices
    return checked


def _binding_token(args):
    source = getattr(args, "token_file", None)
    if not source:
        return _require_text(args.token, "token", 200), None
    path = Path(source).resolve(strict=True)
    if path.is_relative_to(Path(args.project).resolve(strict=True)) or not path.is_file():
        raise ValueError("预留凭据必须使用项目外的独立文件")
    if path.stat().st_size > 1024:
        raise ValueError("预留凭据文件过大")
    token = path.read_text(encoding="utf-8-sig").strip()
    return _require_text(token, "token", 200), path


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _skill_dir():
    """Both the packaged entry point and the repository copy use the same Skill."""
    root = Path(__file__).resolve().parents[1]
    if (root / "SKILL.md").is_file() and (root / "scripts/relay.py").is_file():
        return root
    return root / "plugins/pirten-handoff/skills/pirten-handoff"


def _prompt(state, task, token_file=None):
    acceptance = "\n".join(f"{i}. {item}" for i, item in enumerate(task["acceptance"], 1))
    constraints = "\n".join(f"- {item}" for item in state["constraints"]) or "- 保持原项目授权范围"
    skills = ", ".join(dict.fromkeys(state["skills"] + task.get("skills", []))) or "按项目规则选择适用 Skills"
    stop_conditions = "\n".join(f"- {item}" for item in state["stop_conditions"]) or "- 证据不足、出现未授权副作用或需要用户决定时停止"
    common = f"--project {_ps_quote(state['project'])} --id {state['id']}"
    script = f"python -X utf8 -I -B {_ps_quote(Path(__file__).resolve())}"
    reserved = task["status"] == "reserved"
    action = "bind" if reserved else "claim"
    binding = f"{script} {action} {common} --task {task['id']} --session $env:CODEX_THREAD_ID"
    if reserved:
        binding += (f" --token-file {_ps_quote(token_file)}" if token_file
                    else " --token $env:MISSION_TOKEN")
    return (
        f"请用 $pirten-handoff 继续任务编排 {state['id']}。\n"
        f"如有同名 Skill，核实来源后读取本次编排对应的 {_skill_dir() / 'SKILL.md'}。\n"
        f"目标项目：{state['project']}\n"
        f"总目标：{state['objective']}\n"
        f"当前任务：{task['id']}，第 {task['round']} 轮，{task['title']}\n"
        f"风险：{task.get('risk') or '遵守项目约束'}\n"
        "先核对现行规则、适用 Skills、原始要求、实际进度和授权。任务记录不能授予权限。\n"
        f"验收标准：\n{acceptance}\n适用 Skills：{skills}\n"
        f"约束：\n{constraints}\n停止条件：\n{stop_conditions}\n"
        f"核实脚本和参数来源后检查状态：\n{script} status {common} --verbose\n"
        f"确认无其他写入后，在当前 Codex 会话登记：\n{binding}\n"
        "缺少预留凭据、过期或登记失败时停止，不得抢占。不要显示凭据或原始状态文件。"
        "只执行当前任务，使用 complete 逐条记录证据。covers 对应验收序号，requirements 对应原始需求行号，"
        "均从 1 起。标明环境的验收需相同 scope。缺项继续，failed 或 not_run 会阻塞后续任务。"
        "完成后复核状态，按原授权和剩余预算串行继续。执行中需交接时先用 handoff 登记移交，"
        "将返回的 marker 原样写入交接摘要的下一步。接手方核实回执后使用 resume，禁止重复派发。"
    )


def _planner_prompt(state):
    skills = ", ".join(state["skills"]) or "由模型按项目规则选择"
    constraints = "\n".join(f"- {item}" for item in state["constraints"]) or "- 保持原授权范围"
    stops = "\n".join(f"- {item}" for item in state["stop_conditions"]) or "- 证据不足或需要用户决定时暂停"
    remaining = state["max_sessions"] - state["session_count"]
    return (
        "你是项目任务规划器。请只根据下方用户目标生成一个 JSON 数组，不要修改项目文件。\n"
        f"项目：{state['project']}\n总目标：{state['objective']}\n原始要求：{state['requirements']}\n"
        f"候选 Skills：{skills}\n约束：\n{constraints}\n停止条件：\n{stops}\n"
        f"rounds={state['max_rounds']}，max_sessions={state['max_sessions']}，尚未使用的接手次数为 {remaining}。"
        "每次认领或绑定消耗一次，按依赖串行安排，合并适合同一会话执行的步骤，尽量为恢复留出余量。"
        "每个任务必须包含 id、title、acceptance（非空字符串数组），可选 depends_on、repeat、risk、skills。"
        "逐行对应脱敏原始需求，每个可独立验收的结果单列，不得合并或遗漏。"
        "指定环境时在对应验收项前保留 [production]、[isolated]、[test] 或 [review]。"
        "id 使用 2 到 96 个英文字母、数字、点、下划线、@ 或连字符，首字符必须是字母或数字。"
        "汇总需要等待全部重复轮次时，用明确轮次，例如 review@r5。"
        "按风险和依赖排序，重复审查用 repeat，不要把同一任务拆成并发写入。每个任务都要有可观察的验收证据。"
    )


def _deep_link(state, task, prompt):
    query = urlencode({"path": state["project"], "prompt": prompt}, quote_via=quote, safe="")
    return "codex://threads/new?" + query


def init(args):
    project = Path(args.project).resolve(strict=True)
    mission_id = args.id
    path = _path(project, mission_id)
    requirements = args.requirements
    if args.requirements_file:
        requirements = Path(args.requirements_file).read_text(encoding="utf-8-sig")
    if not requirements:
        requirements = args.objective
    state = {
        "schema": 1,
        "id": mission_id,
        "project": str(project),
        "objective": _require_text(args.objective, "objective", 4000),
        "requirements": _require_text(requirements, "requirements", 20_000),
        "constraints": [item.strip() for item in args.constraint if item.strip()],
        "skills": [item.strip() for item in getattr(args, "skill", []) if item.strip()],
        "stop_conditions": [item.strip() for item in getattr(args, "stop_condition", []) if item.strip()],
        "max_rounds": _positive(args.rounds, "rounds"),
        "max_sessions": _positive(args.max_sessions, "max-sessions"),
        "max_attempts": _positive(getattr(args, "max_attempts", 2), "max-attempts"),
        "status": "intake",
        "session_count": 0,
        "dispatch_count": 0,
        "failure_count": 0,
        "tasks": [],
        "events": [],
        "created_at": _now(),
        "updated_at": _now(),
    }
    _event(state, "created", objective=state["objective"])
    if getattr(args, "action", None) == "analyze":
        root = Path.cwd().resolve()
        if not project.is_relative_to(root) or path.is_relative_to(root):
            raise ValueError("请在 App 根目录启动，任务状态须位于其外")
        if args.mode == "analysis-only" and any(_scope(label) not in (None, "review") for label in _requirements(state)):
            raise ValueError("仅分析的要求须用 review 范围，不能替代实施验收")
        state.update(schema=3, coordination=dict(origin=args.session, root=str(root), sessions={}, mode=args.mode))
        state["tasks"] = _expand(_validate_tasks([dict(
            id="lead", title="主会话分析、审查与最终复验", acceptance=_requirements(state))]))
        lead = state["tasks"][0]
        coord.enroll(state, lead, args.session)
        _take(state, lead, args.session)
        coord.check_budget(state)
    if getattr(args, "action", None) == "begin":
        # One lock and one durable write: a duplicate start cannot take a second slot.
        tasks = _load_tasks(args.tasks) if args.tasks else _ordinary_plan(state)
        if any(t["repeat"] > state["max_rounds"] for t in tasks):
            raise ValueError("单项重复次数超出预算")
        state["tasks"] = _expand(tasks)
        if len(state["tasks"]) > state["max_sessions"]:
            raise ValueError("执行名额不足以覆盖任务计划")
        state["status"] = "planned"
        _event(state, "planned", task_count=len(state["tasks"]))
        task = _next_task(state)
        if not task:
            raise ValueError("未找到可执行任务")
        _take(state, task, args.session)
    with _lock(path):
        if path.exists():
            raise ValueError(f"任务已存在：{path}")
        _write(path, state)
    return {"ok": True, "mission": state, "file": str(path)}


def _ordinary_plan(state):
    labels = _requirements(state)
    # Keep final verification independent of implementation. Live conditions
    # should not block unrelated local checks when a separate slot exists.
    live = [label for label in labels if _scope(label) == "production"]
    local = [label for label in labels if _scope(label) != "production"]
    split = bool(live and local and state["max_sessions"] >= 3)
    tasks = [dict(id="work", title="按原始要求实施", acceptance=[state["objective"]]),
             dict(id="verify", title="逐项核实原始要求", depends_on=["work"],
                  acceptance=local if split else labels)]
    if split:
        tasks.append(dict(id="live", title="核实正式业务行为", depends_on=["verify"], acceptance=live))
    return _validate_tasks(tasks)


def plan(args):
    project = Path(args.project).resolve(strict=True)
    path = _path(project, args.id)
    tasks = _load_tasks(args.tasks)
    with _lock(path):
        state = _read(path)
        if "coordination" in state:
            raise ValueError("主任务须由当前主会话使用 publish 发布计划")
        if state["status"] not in ("intake", "planned", "paused"):
            raise ValueError("只有 intake、planned 或 paused 任务可以重新编排")
        if any(item["status"] in ("in_progress", "reserved") for item in state["tasks"]):
            raise ValueError("已有任务正在执行或预留，不能重新编排")
        if any(item["status"] == "completed" for item in state["tasks"]):
            raise ValueError("不能覆盖已验收的计划，请通过 reconcile 向后续任务追加要求")
        if any(item["repeat"] > state["max_rounds"] for item in tasks):
            raise ValueError("任务 repeat 不能超过任务的 rounds 上限")
        state["tasks"] = _expand(tasks)
        if state["status"] != "paused":
            state["status"] = "planned"
        _event(state, "planned", task_count=len(state["tasks"]))
        _write(path, state)
    return {"ok": True, "mission": state, "file": str(path)}


def draft(args):
    """Return a bounded planning prompt without changing project files."""
    path = _path(args.project, args.id)
    state = _read(path)
    result = {"ok": True, "mission": state["id"], "prompt": _planner_prompt(state), "file": str(path)}
    if "coordination" in state:
        result["prompt"] += ("每项必须有 requirements 数组，按原始要求从 1 起编号，覆盖全部要求。"
                             "lead 为保留 ID，主会话负责独立终验，不占额外执行名额。")
    if getattr(args, "output", None):
        output = Path(args.output).resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result["prompt"] + "\n", encoding="utf-8")
        result["output"] = str(output)
    return result


def _turn_history():
    return closing(sqlite3.connect((_home()/"thread_history_1.sqlite").as_uri()+"?mode=ro",
                                   uri=True, timeout=1))


def _latest_turn(session, db=None):
    if db is None:
        with _turn_history() as history:
            return _latest_turn(session, history)
    row = db.execute("SELECT status FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal "
                     "DESC LIMIT 1", (session,)).fetchone()
    return row[0] if row else None


def _worker_turns(state):
    """Observe every active worker. A release always checks the owner again."""
    if coord.phase(state) != "execution" or not (_home()/"thread_history_1.sqlite").is_file():
        return {}
    turns = {}
    try:
        with _turn_history() as db:
            for worker in state["tasks"][1:]:
                if worker["status"] == "in_progress" and not worker.get("pending_handoff"):
                    status = _latest_turn(worker["owner_session"], db)
                    turns[worker["id"]] = status if status in (*coord.ENDED_TURNS, "inProgress") else "unknown"
    except sqlite3.Error:
        return {t["id"]: "unknown" for t in state["tasks"][1:] if t["status"] == "in_progress"}
    return turns


def _brief_snapshot(args, path):
    if path.with_suffix(".json.lock").exists():
        return None
    state = _read(path)
    if ("coordination" not in state or not Path(state["coordination"]["root"]).samefile(Path.cwd())
            or not Path(state["project"]).samefile(args.project)):
        raise ValueError("需要在原 App 根目录核对主任务编排")
    expired = any(_reservation_expired(t) for t in state["tasks"] if t["status"] == "reserved")
    review = _review(state)
    view = coord.brief(state, os.environ.get("CODEX_THREAD_ID"), _next_task(state),
                       review, expired, _coverage(state), _worker_turns(state))
    return view, (state.get("progress_seq"), review["revision"])


def brief(args):
    """Wait only while the lead is parked. Never hold a lock or reclaim an assignment."""
    path = _path(args.project, args.id)
    seconds = _nonnegative(getattr(args, "wait", 0), "wait")
    if seconds > 120:
        raise ValueError("wait 最多 120 秒")
    deadline = time.monotonic() + seconds
    initial = None
    while True:
        snapshot = _brief_snapshot(args, path)
        remaining = deadline - time.monotonic()
        if snapshot is None:
            if remaining <= 0:
                raise ValueError("任务更新中，稍后重新核对")
        else:
            view, _ = snapshot
            if not seconds:
                return view
            if initial is not None and snapshot != initial:
                return dict(view, wait_reason="changed")
            if (view["next_action"] not in ("wait_for_binding", "wait_for_worker", "wait_for_takeover")
                    or any(view["sources"][key] for key in ("pending", "removed", "unmapped"))):
                return dict(view, wait_reason="not_waiting")
            if remaining <= 0:
                return dict(view, wait_reason="timeout")
            initial = snapshot
        time.sleep(min(1, remaining))


def context(args):
    """Rebuild the working set without exposing assignments or raw user messages."""
    path = _path(args.project, args.id)
    if path.with_suffix(".json.lock").exists():
        raise ValueError("任务更新中，请重新读取")
    state = _read(path)
    session = os.environ.get("CODEX_THREAD_ID")
    if ("coordination" not in state or not Path(state["coordination"]["root"]).samefile(Path.cwd())
            or not args.project.samefile(state["project"])):
        raise ValueError("请在原 App 根核对主任务")
    lead = state["tasks"][0]
    target = _find(state, args.task)
    if session != lead["owner_session"] and not (
            session and session == target["owner_session"] and target["status"] == "in_progress"
            and not target.get("pending_handoff")):
        raise ValueError("仅当前主会话或本项持有者可提取工作上下文")
    review = _review(state)
    items = {t["id"]: t for t in state["tasks"]}
    related = set(items) if target is lead else {"lead", target["id"]}
    stack = list(target["depends_on"])
    while stack:
        key = stack.pop()
        if key not in related:
            related.add(key)
            stack.extend(items[key]["depends_on"])
    records = []
    for key, task in items.items():
        if key not in related:
            continue
        points = task.get("checkpoints", [])
        latest = next((e for e in reversed(points) if e["attempt"] == task["attempts"]), None)
        fields = ("id", "title", "status", "attempts", "executor", "depends_on", "requirements", "acceptance",
                  "skills", "risk", "feedback", "deferred_reason", "result", "review", "history", "watch")
        record = {field: task[field] for field in fields if field in task}
        record["milestones"] = [dict(session=e["session"], attempt=e["attempt"], at=e["at"],
                                     decision=e.get("decision"), next_step=e["next_step"],
                                     findings=[p["value"] for p in e["evidence"] if p["status"] == "passed"])
                                for e in points]
        record["next_step"] = latest["next_step"] if latest and task["status"] == "in_progress" else None
        records.append(record)
    return dict(ok=True, id=args.id, task=args.task, objective=state["objective"],
                requirements=dict(enumerate(_requirements(state), 1)), constraints=state["constraints"],
                stop_conditions=state["stop_conditions"], skills=state["skills"], records=records,
                budget=coord.budget(state), max_attempts=state["max_attempts"],
                read_only=target.get("assignment", {}).get("read_only", False),
                source_review=review, source_map=state.get("source_map", {}),
                coordination=coord.details(state, _next_task(state), review, _worker_turns(state)),
                coverage=_coverage(state))


def status(args):
    path = _path(args.project, args.id)
    with _lock(path):
        state = _read(path)
        expired = _clear_expired_reservations(state)
        if expired:
            _write(path, state)
    pending = sum(item["status"] == "pending" for item in state["tasks"])
    active = sum(item["status"] in ("reserved", "in_progress") for item in state["tasks"])
    completed = sum(item["status"] == "completed" for item in state["tasks"])
    blocker = _dispatch_blocker(state)
    upcoming = None if blocker else _next_task(state)
    if not blocker and not upcoming:
        blocker = "no_ready_task"
    result = {"ok": True, "id": state["id"], "status": state["status"], "file": str(path),
            "dispatch": {"next_task": upcoming["id"] if upcoming else None, "reason": blocker},
            "session_count": state["session_count"], "max_sessions": state["max_sessions"],
            "max_rounds": state["max_rounds"], "tasks": {"pending": pending, "active": active,
            "completed": completed, "total": len(state["tasks"])}, "updated_at": state["updated_at"],
            "skills": state.get("skills", []), "stop_conditions": state.get("stop_conditions", [])}
    result["coverage"] = _coverage(state)
    result["handoff_slots"] = max(0, state["max_sessions"] - state["session_count"] - pending)
    if "coordination" in state:
        result["handoff_slots"] = max(0, state["max_sessions"] - state["session_count"] - coord.reserved_seats(state))
        if not getattr(args, "verbose", False):
            result["coordination"] = coord.details(state, _next_task(state), worker_turns=_worker_turns(state))
    if getattr(args, "verbose", False):
        result["source_review"] = _review(state)
        if "coordination" in state:
            info = coord.details(state, _next_task(state), result["source_review"], _worker_turns(state))
            info["expired"] = any(_reservation_expired(t) for t in state["tasks"] if t["status"] == "reserved")
            if info["expired"] and info["next_action"] == "bind":
                info["next_action"] = "inspect"
            result["coordination"] = info
        result["source_map"] = state.get("source_map", {})
        result["requirement_list"] = _requirements(state)
        result.update(project=state["project"], objective=state["objective"],
                      requirements=state["requirements"], constraints=state["constraints"],
                      max_attempts=state["max_attempts"])
        result["task_list"] = [_public_task(item) for item in state["tasks"]]
        result["events"] = state.get("events", [])[-20:]
    return result


def _coordinated(args, path):
    state = _read(path)
    if ("coordination" not in state or not Path(state["coordination"]["root"]).samefile(Path.cwd())
            or not Path(state["project"]).samefile(args.project)):
        raise ValueError("主任务、项目或 App 根目录不匹配")
    review = _review(state)
    coord.check_revision(state, review, args.revision)
    return state, review


def publish(args):
    """Seal the whole dependency graph in the same transaction that ends analysis."""
    tasks = _load_tasks(args.tasks, coordinated=True)
    summary = _require_text(args.summary, "分析结论", 4000)
    path = _path(args.project, args.id)
    with _lock(path):
        state, review = _coordinated(args, path)
        lead = coord.require_lead(state, args.session, "analysis")
        coord.check_sources(review)
        for task in tasks:
            task["executor"] = coord.executor(state, task)
        coord.check_plan(tasks, _requirements(state), _scope)
        if (any(t["repeat"] > state["max_rounds"] for t in tasks)
                or sum(t["repeat"] for t in tasks if not coord.local(t)) + state["session_count"] > state["max_sessions"]):
            raise ValueError("计划超出 rounds 或 max_sessions 预算")
        workers = _expand(tasks)
        if any(not TASK_ID.fullmatch(t["id"]) for t in workers):
            raise ValueError("展开后的任务 ID 过长")
        lead["acceptance"] = _requirements(state)
        state["tasks"].extend(workers)
        coord.check_budget(state)
        state["coordination"]["plan_summary"] = summary
        _event(state, "published", session=args.session, task_count=len(workers))
        _write(path, state)
    return dict(ok=True, phase="dispatch", next_task=_next_task(state)["id"])


def _apply_changes(state, session, changes, reason, requeued=None):
    if requeued and coord.phase(state) in ("execution", "blocked"):
        # No graph edits or changes to peers until the entire read group has stopped.
        coord.require_lead(state, session, "execution", "blocked")
        if changes != [{"task": requeued, "executor": "lead"}]:
            raise ValueError("并行收回期间只能把本项改由主会话自办")
    else:
        coord.require_lead(state, session, "dispatch", "review", "waiting")
    diffs = coord.change_plan(state, changes)
    _validate_graph(state["tasks"][1:])
    _event(state, "replanned", session=session, changes=diffs, reason=reason)


def reshape(args):
    """Partition untouched criteria, inheriting the union of all incoming and outgoing edges."""
    data = json.loads(args.spec.read_text(encoding="utf-8-sig"))
    reason = _require_text(args.reason, "拆分或合并依据", 2000)
    path = _path(args.project, args.id)
    with _lock(path):
        state, review = _coordinated(args, path)
        coord.require_lead(state, args.session, "dispatch", "review", "waiting")
        coord.check_sources(review)
        if not isinstance(data, dict) or set(data) != {"replace", "parts"}:
            raise ValueError("按 replace 和 parts 指定拆分或合并")
        keys, parts = data["replace"], data["parts"]
        if (not isinstance(keys, list) or not keys or len(set(keys)) != len(keys)
                or not isinstance(parts, list) or not parts or len(coord.normalized(reason)) < 6):
            raise ValueError("需要不重复的原任务、非空新任务和明确依据")
        originals = [_find(state, key) for key in keys]
        if any(t["status"] != "pending" or t["attempts"] or t.get("history") or t["base_id"] != t["id"]
               or t["id"] == "lead" or set(keys).intersection(t["depends_on"]) for t in originals):
            raise ValueError("只能调整互不依赖、无尝试历史的未开工非重复任务")
        reserved = {t["id"] for t in state["tasks"]}
        for old in state["coordination"].get("replacements", []):
            reserved.update(old["replace"])
        remaining = {(t["id"], n): label for t in originals for n, label in enumerate(t["acceptance"], 1)}
        required = {n for t in originals for n in t["requirements"]}
        parents = list(dict.fromkeys(d for t in originals for d in t["depends_on"]))
        skills = list(dict.fromkeys(s for t in originals for s in t["skills"]))
        risks = "；".join(dict.fromkeys(t["risk"] for t in originals if t.get("risk")))
        watches = list(dict.fromkeys(f for t in originals for f in t.get("watch", [])))
        result, assigned = [], set()
        for part in parts:
            if not isinstance(part, dict) or set(part) - {"id", "title", "items", "requirements", "executor"}:
                raise ValueError("新任务仅允许编号、标题、原验收项引用、需求和执行者")
            key, ids = part["id"], part["requirements"]
            if not isinstance(key, str) or not TASK_ID.fullmatch(key) or key in reserved:
                raise ValueError("新编号无效或已用过")
            reserved.add(key)
            labels, linked = [], set()
            if not isinstance(part["items"], list):
                raise ValueError("items 必须逐条指定原验收项")
            for old, index in part["items"]:
                if type(index) is not int or (old, index) not in remaining:
                    raise ValueError("验收项不存在或重复使用")
                labels.append(remaining.pop((old, index)))
                linked.update(_find(state, old)["requirements"])
            if not isinstance(ids, list) or not set(ids) <= linked:
                raise ValueError("不得引入无关需求")
            assigned.update(ids)
            result.append(dict(id=key, title=part["title"], acceptance=labels, requirements=ids,
                               executor=coord.executor(state, part), skills=skills, risk=risks,
                               **({"watch": watches} if watches else {})))
        if remaining or assigned != required:
            raise ValueError("必须完整保留所有验收条件及原始要求")
        fresh = _expand(_validate_tasks(result, coordinated=True))
        for task in fresh:
            task["depends_on"] = list(parents)
        position = min(state["tasks"].index(t) for t in originals)
        state["tasks"] = [t for t in state["tasks"] if t["id"] not in keys]
        new_ids = [t["id"] for t in fresh]
        for task in state["tasks"]:
            task["depends_on"] = list(dict.fromkeys(
                d for dep in task["depends_on"] for d in (new_ids if dep in keys else [dep])))
        state["tasks"][position:position] = fresh
        coord.check_plan(state["tasks"][1:], _requirements(state), _scope)
        _validate_graph(state["tasks"][1:])
        coord.check_budget(state)
        state["coordination"].setdefault("replacements", []).append(dict(
            replace=keys, parts=parts, originals=originals, reason=reason, session=args.session, at=_now()))
        _event(state, "reshaped", session=args.session, replaced=keys, tasks=new_ids, reason=reason)
        _write(path, state)
    return dict(ok=True, replaced=keys, tasks=new_ids, schedule=coord.schedule(coord.dependencies(state)))


def replan(args):
    """Modify a published plan in place without allocating, revoking or resuming a session."""
    path = _path(args.project, args.id)
    changes = json.loads(args.changes.read_text(encoding="utf-8-sig"))
    reason = _require_text(args.reason, "调整依据", 2000)
    if len(coord.normalized(reason)) < 6:
        raise ValueError("请说明调整执行者或依赖的具体依据")
    with _lock(path):
        state, review = _coordinated(args, path)
        coord.check_sources(review)
        _apply_changes(state, args.session, changes, reason)
        coord.check_budget(state)
        _write(path, state)
    info = coord.details(state, _next_task(state))
    return dict(ok=True, phase=info["phase"], ready_tasks=info["ready_tasks"],
                waiting_on=info["waiting_on"], reserved_seats=info["reserved_seats"])


def _select_work(state, review, args):
    phases = ("dispatch", "review") if args.defer_review else ("dispatch",)
    parallel = getattr(args, "parallel_read", False)
    if parallel and coord.phase(state) == "execution":
        group = coord.readers(state)
        if (not group or any(t["status"] == "reserved" or t.get("pending_handoff") for t in group)
                or any(t["status"] == "blocked" for t in state["tasks"])):
            raise ValueError("并行只读须先核实已绑定的只读执行者，禁止与写入或交接重叠")
        for reader in group:
            _check_reader(state, reader)
        phases = ("execution",)
    lead = coord.require_lead(state, args.session, *phases)
    coord.check_sources(review)
    coord.check_budget(state)
    task = _find(state, args.task)
    if not _ready(state, task) or coord.local(task) != (args.action == "start-local"):
        raise ValueError("请按 ready_tasks 和 executor 选择就绪项及对应的执行方式")
    if parallel and (not task.get("watch") or any(_scope(s) != "review" for s in task["acceptance"])):
        raise ValueError("并行只读限定为声明 watch 且全部使用 [review] 的独立审查")
    for item in state["tasks"]:
        if item["status"] == "completed" and item["id"] in task["depends_on"]:
            _verify_files(args.project, item)
    return lead, task


def start_local(args):
    """Move the lead's only writing slot to a planned task, without a dispatch or a new seat."""
    path = _path(args.project, args.id)
    with _lock(path):
        state, review = _coordinated(args, path)
        lead, task = _select_work(state, review, args)
        lead["status"] = "waiting"
        task.update(status="in_progress", owner_session=args.session, started_at=_now(),
                    attempts=task["attempts"] + 1)
        _event(state, "local_started", task=args.task, session=args.session)
        _write(path, state)
    return dict(ok=True, phase="local", task=_public_task(task), session_count=state["session_count"])


def assign(args):
    """Reserve exactly one worker. The caller still needs explicit App creation authority."""
    path = _path(args.project, args.id)
    token, token_file = _binding_token(args)
    if token_file.is_relative_to(Path.cwd().resolve()):
        raise ValueError("预留文件须在 App 根目录外")
    with _lock(path):
        state, review = _coordinated(args, path)
        _, task = _select_work(state, review, args)
        common = f"--project {_ps_quote(state['project'])} --id {state['id']}"
        assignment = uuid4().hex
        prompt = (f"$pirten-handoff 执行独立任务 {state['id']}/{task['id']}。主会话 {args.session}。"
                  f"先核对项目规则、授权和 {_skill_dir() / 'SKILL.md'}，在 App 根核对 "
                  f"mission.py status {common} --verbose。按主任务编排流程绑定 "
                  f"bind {common} --task {task['id']} --session $env:CODEX_THREAD_ID "
                  f"--assignment {assignment} --token-file {_ps_quote(token_file)}。只处理本项，完成后交回主会话审查。")
        if args.parallel_read:
            prompt += " 本项仅限并行只读审查，禁止修改任何项目文件。核对 watch 和并行持有者，发现变化立即交回。"
        coord.park(state, task, args.session, token, prompt, _relay().snapshot(args.project), _now(), assignment,
                   args.parallel_read)
        if args.parallel_read:
            task["assignment"]["files"] = _fingerprint(args.project, task)
        _event(state, "assigned", task=args.task, session=args.session, assignment=assignment)
        _write(path, state)
    return dict(ok=True, task=args.task, assignment=assignment, prompt=prompt, ttl_seconds=RESERVATION_TTL_SECONDS)


def _reroute(state, args, reason, requeued=None):
    if getattr(args, "changes", None):
        changes = json.loads(args.changes.read_text(encoding="utf-8-sig"))
        _apply_changes(state, args.session, changes, reason, requeued)
    coord.check_budget(state)


def _acceptance_check(task, reason, project):
    _verify_files(project, task)
    if task["submitted_git"] != _relay().snapshot(project):
        raise ValueError("回传后 Git 状态已变化，请复核变更并退回重验")
    if OPEN_RESULT.search(reason) or coord.normalized(reason) in coord.previous_observations(task, include_current=True):
        raise ValueError("请记录主会话独立复核的具体结果")


def review_batch(args):
    """Review one stable set. A stale/invalid verdict must not consume any other result."""
    data = json.loads(args.verdicts.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not data:
        raise ValueError("需要非空审查决定数组")
    path = _path(args.project, args.id)
    with _lock(path):
        state, review = _coordinated(args, path)
        coord.require_lead(state, args.session, "review")
        coord.check_sources(review)
        accepted, returned, reasons = {}, {}, set()
        for row in data:
            if not isinstance(row, dict) or set(row) != {"task", "decision", "reason"}:
                raise ValueError("每项须有 task、decision 和 reason")
            key = row["task"]
            task = _find(state, key)
            reason = _require_text(row["reason"], "审查依据", 2000)
            normal = coord.normalized(reason)
            if (key in accepted or key in returned or task["status"] != "submitted"
                    or len(normal) < 6 or normal in reasons):
                raise ValueError("逐项独立复核已回传的结果，不得重复")
            reasons.add(normal)
            if row["decision"] == "accept":
                _acceptance_check(task, reason, args.project)
                accepted[key] = reason
            elif row["decision"] == "return":
                returned[key] = reason
            else:
                raise ValueError("仅支持 accept 或 return")
        if args.changes and not returned:
            raise ValueError("仅退回时可以同时改派")
        affected = coord.reopen_branches(state, returned) if returned else []
        if set(accepted).intersection(affected):
            raise ValueError("退回范围与通过项冲突")
        for key, reason in accepted.items():
            _find(state, key).update(status="completed", review=dict(session=args.session, reason=reason, at=_now()))
        _reroute(state, args, "按逐项审查结果调整返工安排")
        _event(state, "batch_review", session=args.session, accepted=list(accepted), returned=list(returned))
        _write(path, state)
    return dict(ok=True, accepted=list(accepted), affected=affected, phase=coord.phase(state))


def review_work(args):
    """Accept a submitted result, or invalidate the reviewed work and its dependants."""
    path = _path(args.project, args.id)
    reason = _require_text(args.reason, "复核依据", 2000)
    with _lock(path):
        state, review = _coordinated(args, path)
        coord.require_lead(state, args.session, "review", "dispatch", "final", "waiting")
        coord.check_sources(review)
        task = _find(state, args.task)
        if task["id"] == "lead" or (task["status"] != "submitted" and not (
                args.decision == "return" and task["status"] == "completed")):
            raise ValueError("只能验收已回传的结果，或退回已审查的执行任务")
        if len(coord.normalized(reason)) < 6:
            raise ValueError("请记录可核实的独立复核依据")
        if args.decision == "accept":
            if getattr(args, "changes", None):
                raise ValueError("仅退回时可以同时改派")
            _acceptance_check(task, reason, args.project)
            task.update(status="completed", review=dict(session=args.session, reason=reason, at=_now()))
            affected = [task["id"]]
        else:
            affected = coord.reopen_branches(state, {task["id"]: reason})
            _reroute(state, args, reason)
        _event(state, args.decision, session=args.session, task=args.task, affected=affected)
        _write(path, state)
    return dict(ok=True, phase=coord.phase(state), affected=affected)


def defer(args):
    """Only a reviewed, branch-specific obstacle can relinquish the global stop."""
    path = _path(args.project, args.id)
    reason = _require_text(args.reason, "局部阻塞及停写依据", 2000)
    with _lock(path):
        state, review = _coordinated(args, path)
        lead = coord.require_lead(state, args.session, "blocked", "dispatch", "review")
        task = _find(state, args.task)
        if task is lead or lead["status"] != "in_progress" or len(coord.normalized(reason)) < 6:
            raise ValueError("仅可搁置执行分支，须说明停写和影响范围")
        if state["status"] == "blocked":
            if task["status"] != "blocked":
                raise ValueError("必须先核对当前阻塞项")
        else:
            coord.check_sources(review)
            if not _ready(state, task):
                raise ValueError("仅能搁置已阻塞或尚未启动的就绪分支")
        task.update(status="deferred", deferred_reason=reason)
        coord.sync_lead(state)
        _event(state, "deferred", task=args.task, session=args.session, reason=reason)
        _write(path, state)
    return dict(ok=True, phase=coord.phase(state), task=args.task)


def _require_ended(session):
    if _latest_turn(session) not in coord.ENDED_TURNS:
        raise ValueError("无法核实原会话已结束")


def release(args):
    """Return unfinished work to the lead without claiming success or authorizing a retry."""
    path = _path(args.project, args.id)
    reason = _require_text(args.reason, "停写依据", 2000)
    step = _require_text(args.next_step, "恢复建议", 1000)
    if min(len(coord.normalized(text)) for text in (reason, step)) < 6:
        raise ValueError("请具体说明停写原因和可核对的下一步")
    with _lock(path):
        state, _ = _coordinated(args, path)
        lead = state["tasks"][0]
        task = _find(state, args.task)
        if (coord.phase(state) not in ("local", "execution") or task is lead
                or task["status"] != "in_progress" or lead["status"] != "waiting"
                or task.get("pending_handoff")):
            raise ValueError("仅能交回正在执行且没有在途移交的分支")
        owner = task["owner_session"]
        if args.force or args.previous_session is not None:
            coord.require_lead(state, args.session, "execution")
            if not args.force or args.previous_session != owner:
                raise ValueError("主会话收回中断任务须核对原持有者并同时指定 --previous-session 和 --force")
            _require_ended(owner)
        elif args.session != owner:
            raise ValueError("仅当前执行者可主动交回，主会话不得抢占")
        if not coord.local(task):
            _track_source(state, owner)
            _close_source(state, owner)
        # A real interruption has no verdict. Keep it distinct from an unstarted
        # deferred task, so requeue archives this attempt and rechecks both budgets.
        interrupted = dict(kind="reclaimed" if args.force else "released", session=args.session,
                           next_step=step, at=_now())
        task.update(status="blocked", result=dict(summary=reason, evidence=[], interruption=interrupted))
        coord.sync_lead(state)
        _event(state, interrupted["kind"], session=args.session, task=args.task, owner=owner)
        _write(path, state)
    return dict(ok=True, task=args.task, phase=coord.phase(state),
                next_action="inspect_return" if state["status"] == "blocked" else "drain_readers")


def recover_lead(args):
    """Recover an ended Desktop lead only, after an explicit, revision-bound review."""
    path = _path(args.project, args.id)
    reason = _require_text(args.reason, "停写核对依据", 2000)
    with _lock(path):
        state, _ = _coordinated(args, path)
        lead = coord.require_lead(state, args.previous_session, "analysis", "dispatch", "review", "final",
                                  "execution", "blocked", "paused", "local", "waiting")
        old = lead["owner_session"]
        _require_ended(old)
        coord.check_budget(state, 1)
        coord.enroll(state, lead, args.session)
        _close_source(state, old)
        _track_source(state, args.session)
        lead["owner_session"] = args.session
        local = coord.active_local(state)
        if local:
            local["owner_session"] = args.session
        state["session_count"] += 1
        _event(state, "lead_recovered", session=args.session, source=old, reason=reason)
        _write(path, state)
    return dict(ok=True, phase=coord.phase(state), session_count=state["session_count"])


def next_task(args):
    path = _path(args.project, args.id)
    with _lock(path):
        state = _read(path)
        expired = _clear_expired_reservations(state)
        if expired:
            _write(path, state)
    _require_dispatch(state)
    task = _next_task(state)
    if task is None:
        raise ValueError("当前没有可派发任务，请检查依赖、阻塞项或完成状态")
    prompt = _prompt(state, task)
    result = {"ok": True, "mission": state["id"], "task": _public_task(task), "prompt": prompt}
    if getattr(args, "link", False):
        result["link"] = _deep_link(state, task, prompt)
    return result


def reserve(args):
    """Atomically reserve the next task before asking the Desktop to create a chat."""
    path = _path(args.project, args.id)
    token, token_file = _binding_token(args)
    with _lock(path):
        state = _read(path)
        _clear_expired_reservations(state)
        _require_dispatch(state)
        task = _next_task(state)
        if task is None:
            raise ValueError("当前没有可派发任务，请检查依赖、阻塞项或完成状态")
        task.update(status="reserved", reservation=token, reserved_at=_now())
        state["dispatch_count"] += 1
        _event(state, "reserved", task=task["id"])
        _write(path, state)
    prompt = _prompt(state, task, token_file)
    result = {"ok": True, "mission": state["id"], "task": _public_task(task), "prompt": prompt}
    if token_file is None:
        result["reservation"] = token
    if getattr(args, "link", False):
        result["link"] = _deep_link(state, task, prompt)
    return result


def bind(args):
    path = _path(args.project, args.id)
    if not SESSION_ID.fullmatch(args.session):
        raise ValueError("session 必须是 Codex 会话 ID")
    token, _ = _binding_token(args)
    with _lock(path):
        state = _read(path)
        expired = _clear_expired_reservations(state)
        if expired:
            _write(path, state)
        task = _find(state, args.task)
        if "coordination" in state:
            if not Path(state["coordination"]["root"]).samefile(Path.cwd()):
                raise ValueError("须在原 App 根目录绑定")
            coord.check_sources(_review(state))
            coord.check_budget(state)
            coord.verify_binding(state, task, args, token, _relay().snapshot(args.project),
                                 _reservation_expired(task))
            _check_reader(state, task)
        else:
            if task.get("status") != "reserved" or task.get("reservation") != token:
                raise ValueError("预留不存在、已过期或不属于当前任务")
            _require_dispatch(state, exclude_reserved=task["id"])
        task.update(status="in_progress", owner_session=args.session, started_at=_now(),
                    reservation=None, reserved_at=None)
        task["attempts"] += 1
        state["session_count"] += 1
        state["status"] = "active"
        _event(state, "bound", task=args.task, session=args.session)
        _track_source(state, args.session)
        _write(path, state)
    return {"ok": True, "task": _public_task(task), "session_count": state["session_count"]}


def _take(state, task, session):
    _track_source(state, session)
    task.update(status="in_progress", owner_session=session, started_at=_now(),
                reservation=None, reserved_at=None, attempts=task["attempts"] + 1)
    state.update(status="active", session_count=state["session_count"] + 1)
    _event(state, "claimed", task=task["id"], session=session)


def claim(args):
    path = _path(args.project, args.id)
    if not SESSION_ID.fullmatch(args.session):
        raise ValueError("session 必须是 Codex 会话 ID")
    with _lock(path):
        state = _read(path)
        _clear_expired_reservations(state)
        _require_dispatch(state)
        task = _find(state, args.task)
        if not _ready(state, task):
            raise ValueError("任务仍有依赖未完成，或已经被其他会话占用")
        _take(state, task, args.session)
        _write(path, state)
    return {"ok": True, "task": task, "session_count": state["session_count"]}


def _relay():
    """Load the co-distributed verifier, independent of the App working directory."""
    path = _skill_dir() / "scripts/relay.py"
    spec = importlib.util.spec_from_file_location("mission_relay", path)
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    return relay


def _reviewed_marker(args, receipt, expected, relay):
    """A legacy Stop note may have a mistyped work ID. Require an independent Desktop user item."""
    if (getattr(args, "reviewed_marker", None) != expected
            or args.session != os.environ.get("CODEX_THREAD_ID")
            or args.id != "work-" + receipt["turn"]
            or args.id not in relay.field_values(receipt["summary"], "已做改动")[0]):
        return False
    steps = relay.field_values(receipt["summary"], "下一步")[0]
    ids = re.findall(r"\[mission=(work-" + relay.ID.pattern + r") ", steps)
    if (steps.count("[mission=") != 1 or len(ids) != 1 or ids[0] == args.id
            or expected.replace("[mission=" + args.id + " ", "[mission=" + ids[0] + " ") not in steps):
        return False
    path = _home() / "thread_history_1.sqlite"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as history:
        def latest(session):
            return history.execute("SELECT turn_id,status FROM thread_turns WHERE thread_id=? "
                                   "ORDER BY rollout_ordinal DESC LIMIT 1", (session,)).fetchone()

        current = latest(args.session)
        if (not current or current[1] != "inProgress"
                or latest(receipt["source"]) != (receipt["turn"], "completed")):
            return False
        rows = history.execute("SELECT item_json FROM thread_items WHERE thread_id=? AND turn_id=? "
                               "AND item_type='userMessage' ORDER BY rollout_ordinal DESC LIMIT 1",
                               (args.session, current[0])).fetchone()
        if not rows:
            return False
        lines = [line for part in json.loads(rows[0])["content"] if part.get("type") == "text"
                 for line in part["text"].splitlines()]
        return (sum(line.count("[mission=") for line in lines) == 1
                and any(str(args.file.resolve()) in line and expected in line for line in lines))


def _check_receipt(args, pending, owner):
    """Read an existing receipt. A Stop note may only cover the App root."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", args.sha256):
        raise ValueError("需要本次只读校验返回的完整 SHA256")
    root = Path.cwd().resolve()
    relay = _relay()
    receipt = relay.check(args.file, root, args.sha256)
    if receipt.get("claimed_by") != args.session:
        raise ValueError("必须先核实旧会话停止写入，再用 relay.py check --claim 登记本会话")
    next_steps = relay.field_values(receipt["summary"], "下一步")
    if receipt["source"] != owner:
        raise ValueError("交接来源与任务登记不匹配")
    if not any(pending["marker"] in line for line in next_steps):
        if _reviewed_marker(args, receipt, pending["marker"], relay):
            receipt["reviewed_marker"] = True
        else:
            raise ValueError("交接来源或下一步中的移交标记与任务登记不匹配")
    elif getattr(args, "reviewed_marker", None) is not None:
        raise ValueError("原标记已匹配，请使用普通 resume")
    if not root.samefile(pending["root"]):
        raise ValueError("App 项目根与原移交登记不符")
    project = relay.scope(root, pending["repo"])
    if not project.samefile(args.project) or receipt["repo"] not in (".", pending["repo"]):
        raise ValueError("交接文件的目标目录与编排项目不符，请核对 --repo")
    if relay.snapshot(project) != pending["git"]:
        raise ValueError("移交登记后编排项目的 Git 状态已变化，请先复核")
    return receipt


def transfer(args):
    """Move one live attempt across a verified handoff, without a second dispatch."""
    path = _path(args.project, args.id)
    preparing = args.action == "handoff"
    with _lock(path):
        state = _read(path)
        task = _find(state, args.task)
        if state["status"] != "active" or task["status"] != "in_progress":
            raise ValueError("只能移交或接续正在执行的任务")
        owner = task["owner_session"]
        pending = task.get("pending_handoff")
        # Only a previously registered reader can resume into a draining group.
        # It must still present the original receipt, then release without passing.
        reader = task.get("assignment", {}).get("read_only")
        for peer in state["tasks"]:
            if peer is task or peer["status"] not in ("in_progress", "reserved", "blocked"):
                continue
            if reader and peer.get("assignment", {}).get("read_only") and not peer.get("pending_handoff"):
                if peer["status"] == "in_progress" or (not preparing and pending and peer["status"] == "blocked"):
                    continue
            raise ValueError("存在其他活动或阻塞任务，请先核对状态")
        if "coordination" in state:
            # A pending marker already holds the seat that resume will consume.
            if preparing and coord.phase(state) == "waiting":
                raise ValueError("仅剩搁置分支，先核对阻塞和恢复条件")
            coord.check_budget(state, int(preparing and not pending))
            if not Path(state["coordination"]["root"]).samefile(Path.cwd()):
                raise ValueError("须在原 App 根目录交接")
            if preparing:
                coord.check_sources(_review(state))
                _check_reader(state, task)
                if not any(entry["session"] == owner and entry["attempt"] == task["attempts"]
                           for entry in task.get("checkpoints", [])):
                    raise ValueError("本会话尚未登记新进展，交接前请先 checkpoint")
        if preparing and owner != args.session:
            raise ValueError("只有执行中的任务所属会话可以登记移交")
        required = sum(item["status"] == "pending" for item in state["tasks"])
        if ("coordination" not in state and
                state["session_count"] + (required if preparing else 0) >= state["max_sessions"]):
            raise ValueError("max_sessions 不足以移交并保留待执行任务名额")
        if preparing:
            review = _review(state)
            if review.get("pending") or review.get("removed"):
                raise ValueError("移交前先 reconcile 核对用户追加和变化")
            if pending:
                raise ValueError("已有移交登记，请用 status --verbose 核对原标记")
            root = Path.cwd().resolve()
            project = Path(args.project).resolve(strict=True)
            if not project.is_relative_to(root):
                raise ValueError("请在包含目标项目的 App 根目录登记移交")
            marker = f"[mission={state['id']} task={task['id']} handoff={uuid4().hex}]"
            task["pending_handoff"] = {
                "marker": marker, "root": str(root), "repo": str(project.relative_to(root)),
                "git": _relay().snapshot(project),
            }
            _event(state, "handoff_pending", task=args.task, session=owner)
            _write(path, state)
            return {"ok": True, "marker": marker, "skill": str(_skill_dir() / "SKILL.md"),
                    "instruction": "停止项目写入。将 marker 原样放入交接摘要的下一步，注明 Skill 路径和 resume。"}
        if not pending or owner == args.session:
            raise ValueError("没有可供本会话接续的移交登记")
        receipt = _check_receipt(args, pending, owner)
        if "coordination" in state:
            if coord.local(task):
                lead = state["tasks"][0]
                coord.enroll(state, lead, args.session)
                lead["owner_session"] = args.session
            else:
                coord.enroll(state, task, args.session)
        _close_source(state, owner)
        _track_source(state, args.session)
        del task["pending_handoff"]
        task["owner_session"] = args.session
        state["session_count"] += 1
        _event(state, "resumed", task=args.task, session=args.session, source=owner, turn=receipt["turn"],
               reviewed_marker=receipt.get("reviewed_marker", False))
        _write(path, state)
    return {"ok": True, "task": _public_task(task), "session_count": state["session_count"]}


def requeue(args):
    path = _path(args.project, args.id)
    reason = _require_text(args.reason, "reason", 2000)
    force = bool(getattr(args, "force", False))
    with _lock(path):
        state = _read(path)
        if state["status"] in ("stopped", "completed"):
            raise ValueError(f"任务当前状态为 {state['status']}，不能 requeue")
        task = _find(state, args.task)
        if "coordination" in state:
            coord.check_revision(state, _review(state), getattr(args, "revision", None))
            lead = coord.require_lead(state, args.session, "execution", "blocked", "dispatch", "waiting", "review")
            allowed = {"execution": ("reserved", "in_progress"), "blocked": ("blocked",)}
            if task.get("pending_handoff") or task["status"] not in allowed.get(coord.phase(state), ("deferred",)):
                raise ValueError("不能重排已登记移交或已回传的任务")
            if task["status"] == "in_progress":
                if not force:
                    raise ValueError("请先核对执行会话停止写入，人工复核后使用 --force")
                if (task["owner_session"] in state.get("sources", {})
                        or (_home() / "thread_history_1.sqlite").exists()):
                    _require_ended(task["owner_session"])
                _close_source(state, task["owner_session"])
            unstarted = task["status"] == "deferred" and task["result"] is None
            if unstarted:
                task.update(status="pending", feedback=reason)
                task.pop("deferred_reason", None)
            elif task is lead:
                coord.reset_attempt(state, task, reason)
                lead.update(owner_session=args.session, started_at=_now(), attempts=lead["attempts"] + 1)
            else:
                coord.reset_attempt(state, task, reason)
            coord.sync_lead(state)
            _reroute(state, args, reason, requeued=task["id"])
            if not unstarted:
                state["failure_count"] += 1
            _event(state, "requeued", task=args.task, session=args.session, reason=reason)
            _write(path, state)
            return dict(ok=True, status=state["status"], task=_public_task(task))
        if getattr(args, "changes", None):
            raise ValueError("仅主任务支持重排时改派")
        if task["status"] == "in_progress" and task.get("owner_session") != getattr(args, "session", None) and not force:
            raise ValueError("只有任务所属会话可以 requeue，或显式使用 --force")
        if task["status"] not in ("in_progress", "blocked", "reserved"):
            raise ValueError("只有执行中、阻塞或预留任务可以 requeue")
        if task.get("attempts", 0) >= state.get("max_attempts", 2) and not force:
            raise ValueError("已达到 max_attempts，需人工复核后使用 --force")
        if task["status"] in ("in_progress", "blocked"):
            task.setdefault("history", []).append({
                "attempt": task["attempts"], "status": task["status"], "reason": reason,
                "started_at": task.get("started_at"), "completed_at": task.get("completed_at"),
                "result": task.get("result"),
            })
        task.pop("pending_handoff", None)
        task.update(status="pending", owner_session=None, started_at=None,
                    completed_at=None, result=None, reservation=None, reserved_at=None)
        if state["status"] != "paused":
            state["status"] = "planned"
        state["failure_count"] = state.get("failure_count", 0) + 1
        # A previously earned Stop pass belongs to the old attempt.
        state["progress_seq"] = state.get("progress_seq", 0) + 1
        _event(state, "requeued", task=args.task, reason=reason)
        _write(path, state)
    return {"ok": True, "task": _public_task(task), "status": state["status"]}


def _submitted_evidence(args):
    evidence = args.evidence
    if getattr(args, "evidence_file", None):
        evidence = Path(args.evidence_file).read_text(encoding="utf-8-sig")
    return _evidence(evidence)


def checkpoint(args):
    """A verified intermediate milestone, never a substitute for complete."""
    path = _path(args.project, args.id)
    evidence = _submitted_evidence(args)
    step = _require_text(args.next_step, "next-step", 1000)
    with _lock(path):
        state = _read(path)
        task = _find(state, args.task)
        if (state["status"] != "active" or task["status"] != "in_progress"
                or task.get("owner_session") != args.session or task.get("pending_handoff")):
            raise ValueError("只有未移交的活动任务持有者可以登记进展")
        passed = all(item["status"] == "passed" for item in evidence)
        if "coordination" in state and passed and any(
                not e.get("scope") or len(coord.normalized(e["value"])) < 6 for e in evidence):
            raise ValueError("请提供具体的阶段证据和 scope")
        if ("coordination" in state and coord.mode(state) == "analysis-only" and passed
                and any(e.get("scope") != "review" for e in evidence)):
            raise ValueError("仅分析任务的阶段证据须使用 review 范围")
        if passed:
            _check_reader(state, task)
            _coverage(state, task, evidence)
        entries = task.setdefault("checkpoints", [])
        seen = {re.sub(r"\s+", "", e["value"]).casefold() for entry in entries
                for e in entry["evidence"] if e["status"] == "passed"}
        if passed and all(re.sub(r"\s+", "", e["value"]).casefold() in seen for e in evidence):
            raise ValueError("没有新增的验收证据，不能重复登记进展")
        entry = dict(at=_now(), session=args.session, attempt=task["attempts"],
                     next_step=step, evidence=evidence)
        if getattr(args, "decision", None) is not None:
            if "coordination" not in state or not passed:
                raise ValueError("只有主任务通过阶段检查后可登记决定")
            entry["decision"] = _require_text(args.decision, "决定及理由", 2000)
        entries.append(entry)
        if passed:
            state["progress_seq"] = state.get("progress_seq", 0) + 1
        else:
            task["result"] = {"summary": "阶段验收未通过", "evidence": evidence}
            task["status"] = state["status"] = "blocked"
            if "coordination" in state and task["id"] != "lead":
                coord.sync_lead(state)
                if not coord.local(task):
                    _close_source(state, args.session)
        _event(state, "checkpoint" if passed else "blocked", task=args.task, session=args.session)
        _write(path, state)
    return dict(ok=True, mission_status=state["status"], progress=state.get("progress_seq", 0))


def progress(home, root, session, ref):
    """Read the exact linked mission. Never select the most recently edited mission."""
    try:
        root = Path(root).resolve(strict=True)
        project = (root / ref["repo"]).resolve(strict=True)
        if not project.is_relative_to(root) or str(project.relative_to(root)) != ref["repo"]:
            return {"reason": "wrong_project"}
        path = _path(project, ref["id"], home)
        if path.with_suffix(".json.lock").exists():
            return {"reason": "busy"}
        state = _read(path)
        if state["id"] != ref["id"] or not project.samefile(state["project"]):
            return {"reason": "wrong_project"}
        if state["status"] not in ("planned", "active"):
            return {"reason": state["status"]}
        tasks = state["tasks"]
        if "coordination" in state:
            if not Path(state["coordination"]["root"]).samefile(root):
                return {"reason": "wrong_project"}
            stage = coord.phase(state)
            if tasks[0]["owner_session"] == session:
                if stage == "waiting" and not tasks[0].get("pending_handoff"):
                    return {"reason": "waiting_for_dependency"}
                if stage == "execution":
                    return {"reason": "waiting_for_worker"}
            if session in state["coordination"]["sessions"] and not any(
                    t["status"] == "in_progress" and t["owner_session"] == session for t in tasks):
                return {"reason": "returned"}
        if any(t["status"] in ("reserved", "blocked") for t in tasks) and not any(
                t.get("pending_handoff") and t["owner_session"] == session
                and t.get("assignment", {}).get("read_only") for t in tasks):
            return {"reason": "busy"}
        active = [t for t in tasks if t["status"] == "in_progress"]
        if "coordination" in state and len(active) > 1 and active == coord.readers(state):
            if any(t.get("pending_handoff") and t["owner_session"] != session for t in active):
                return {"reason": "busy"}
            active = [t for t in active if t["owner_session"] == session]
        left = state["max_sessions"] - state["session_count"]
        pending = coord.reserved_seats(state)
        if active:
            task = active[0]
            if len(active) != 1 or task["owner_session"] != session or state["status"] != "active":
                return {"reason": "busy"}
            if task.get("pending_handoff"):
                return {"reason": "handoff_pending", "marker": task["pending_handoff"]["marker"],
                        "task": task["id"], "remaining": left}
            action = "resume_work"
        else:
            reason = _dispatch_blocker(state)
            if reason:
                return {"reason": reason}
            task = _next_task(state)
            if not task or not state["events"] or state["events"][-1].get("session") != session or (
                    state["events"][-1]["kind"] != "completed"):
                return {"reason": "no_ready_task"}
            action = "next"
        if not TASK_ID.fullmatch(task["id"]) or left < 0:
            return {"reason": "invalid_mission"}
        seq = state.get("progress_seq", 0)
        if type(seq) is not int or seq < 0:
            return {"reason": "invalid_mission"}
        detail = {}
        if "coordination" in state:
            detail = dict(phase=stage, mode=coord.mode(state), fresh=any(
                e["session"] == session and e["attempt"] == task["attempts"] for e in task.get("checkpoints", [])))
        return dict(reason=None, task=task["id"], action=action, remaining=left, **detail,
                    handoff_slots=max(0, left-pending),
                    outstanding=sum(t["status"] in ("pending", "in_progress") for t in tasks),
                    seq=seq, coverage=_coverage(state))
    except (OSError, KeyError, IndexError, ValueError, TypeError, AttributeError):
        return {"reason": "invalid_mission"}


def relink(args):
    """Repair only an absent link. Never replay a submit or award another Stop pass."""
    root, home = Path.cwd().resolve(), _home()
    project = args.project.resolve(strict=True)
    relay = _relay()
    relay.ensure_external_state(home, root)
    mode, stop = relay.continuation_settings(home)
    if not project.is_relative_to(root) or stop != "bounded" or mode not in ("normal", "both"):
        raise ValueError("需要当前项目已启用的有界复核")
    path = _path(project, args.id)
    folder = relay.project_dir(home, root) / args.session
    with _lock(path):
        state = _read(path)
        task = _find(state, args.task)
        if (state["status"] != "active" or task["status"] != "in_progress" or task.get("pending_handoff")
                or task["owner_session"] != args.session or not project.samefile(state["project"])):
            raise ValueError("需要当前会话独占的在途任务")
        with closing(sqlite3.connect((folder/"counts.db").as_uri()+"?mode=rw", uri=True, timeout=1)) as db:
            db.execute("BEGIN IMMEDIATE")
            hook = json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
            model = hook.get("user_model")
            if (not SESSION_ID.fullmatch(args.turn) or args.turn != hook.get("user_turn")
                    or not relay.pirten_route(Path.home()/".config/magpie/usage.jsonl", model)
                    or hook.get("follow") or hook.get("active_subagents") or hook.get("hard_stop")
                    or hook.get("auto_offered") or any(hook.get(k) == args.turn for k in
                       ("pause_turn", "mute", "failed_turn", "follow_conflict", "asked"))):
                raise ValueError("轮次或关联不符，不能覆盖或重复绑定")
            with closing(sqlite3.connect((home/"thread_history_1.sqlite").as_uri()+"?mode=ro",
                                         uri=True, timeout=1)) as history:
                latest = history.execute("SELECT turn_id,status FROM thread_turns WHERE thread_id=? "
                                         "ORDER BY rollout_ordinal DESC LIMIT 1", (args.session,)).fetchone()
            if latest != (args.turn, "inProgress"):
                raise ValueError("必须核对当前活动轮次")
            hook["follow"] = dict(id=args.id, repo=str(project.relative_to(root)), turn=args.turn, model=model)
            hook.pop("earned_seq", None)
            db.execute("UPDATE state SET data=? WHERE id=1", (json.dumps(hook),))
            db.commit()
    return dict(ok=True, follow="linked", task=args.task)


def _follow(args, result):
    """Link a successful CLI mutation to the current Desktop turn, if opted in."""
    home, root = _home(), Path.cwd().resolve()
    project = Path(args.project).resolve(strict=True)
    relay = _relay()
    mode, stop = relay.continuation_settings(home)
    coordinated = "coordination" in _read(_path(project, args.id))
    if (stop != "bounded" or mode not in ("normal", "both")) and not (
            coordinated and relay.auto_scope(home, root) != "off"):
        return "off"
    if not project.is_relative_to(root):
        return "wrong_project"
    folder = relay.project_dir(home, root) / args.session
    path = relay.counter_path(folder, home / "plugins/data/pirten-handoff-handoff-local", root)
    if not path.is_file():
        return "no_hook_record"
    relay.ensure_external_state(home, root)
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM state WHERE id=1").fetchone()
        hook = json.loads(row[0]) if row else {}
        turn = hook.get("user_turn") or hook.get("root_turn")
        model = hook.get("user_model") if hook.get("user_turn") else hook.get("root_model")
        if not turn or not model or hook.get("pause_turn") == turn:
            return "no_active_turn"
        ref = dict(id=args.id, repo=str(project.relative_to(root)), turn=turn, model=model)
        previous = hook.get("follow")
        if previous and previous != ref and previous.get("turn") == turn:
            hook["follow_conflict"] = turn
        else:
            hook["follow"] = ref
            if hook.get("intake", {}).get("turn") == turn:
                hook["intake"]["linked"] = args.id
            # Only a new, successful milestone or completed task unlocks a pass.
            if (args.action in ("complete", "checkpoint")
                    and result["mission_status"] in ("active", "planned")):
                hook["earned_seq"] = result["progress"]
        db.execute("UPDATE state SET data=? WHERE id=1", (json.dumps(hook),))
        db.commit()
        return "conflict" if hook.get("follow_conflict") == turn else "linked"
    finally:
        db.close()


def complete(args):
    path = _path(args.project, args.id)
    summary = args.summary
    if getattr(args, "summary_file", None):
        summary = Path(args.summary_file).read_text(encoding="utf-8-sig")
    summary = _require_text(summary, "summary", 12_000)
    evidence = _submitted_evidence(args)
    with _lock(path):
        state = _read(path)
        task = _find(state, args.task)
        if task["status"] != "in_progress" or task["owner_session"] != args.session:
            raise ValueError("当前会话没有该任务的有效 claim")
        if task.get("pending_handoff"):
            raise ValueError("任务已登记移交，不能再由原会话完成")
        if state["status"] in ("paused", "stopped", "blocked", "completed"):
            raise ValueError(f"任务当前状态为 {state['status']}，不能提交完成结果")
        _track_source(state, args.session)
        coordinated = "coordination" in state
        worker = coordinated and task["id"] != "lead"
        passed = all(item["status"] in ("passed", "waived") for item in evidence)
        if passed:
            if coordinated:
                coord.check_sources(_review(state))
                _check_reader(state, task)
                if task.get("watch"):
                    task["verified_files"] = _fingerprint(args.project, task)
                    if task.get("assignment", {}).get("read_only") and task["verified_files"] != task["assignment"]["files"]:
                        raise ValueError("审查文件已变化")
                if not worker:
                    for item in state["tasks"][1:]:
                        if item["status"] == "completed":
                            _verify_files(args.project, item)
                coord.check_proofs(state, task, evidence)
                if not worker:
                    coord.check_revision(state, _review(state), getattr(args, "revision", None))
            _verify_finish(state, task, summary, evidence, getattr(args, "confirm_review", None))
        task["result"] = {"summary": summary, "evidence": evidence}
        task["completed_at"] = _now()
        if worker:
            state["tasks"][0]["status"] = "in_progress"
            if not passed and not coord.local(task):
                _close_source(state, args.session)
        if not passed:
            task["status"] = "blocked"
            state["status"] = "blocked"
            _event(state, "blocked", task=args.task, session=args.session)
        elif worker and coord.local(task):
            task["status"] = "completed"
            state["progress_seq"] = state.get("progress_seq", 0) + 1
            _event(state, "local_completed", task=args.task, session=args.session)
        elif worker:
            # Keep the reviewed rows verifiable, but do not import unrelated later
            # turns from a worker that has returned control to its lead.
            if args.session in state.get("sources", {}):
                reviewed = state.get("source_map", {})
                state["sources"][args.session]["closed"] = sorted({
                    key.split("/")[1] for key in reviewed if key.startswith(args.session + "/")})
            task["status"] = "submitted"
            task["submitted_git"] = _relay().snapshot(args.project)
            _event(state, "submitted", task=args.task, session=args.session)
        else:
            task["status"] = "completed"
            state["progress_seq"] = state.get("progress_seq", 0) + 1
            if all(item["status"] in ("completed", "skipped") for item in state["tasks"]):
                state["status"] = "completed"
            else:
                state["status"] = "planned"
            _event(state, "completed", task=args.task, session=args.session)
        if worker:
            coord.sync_lead(state)
        _write(path, state)
    return {"ok": True, "task": task, "mission_status": state["status"],
            "progress": state.get("progress_seq", 0)}


def transition(args):
    path = _path(args.project, args.id)
    with _lock(path):
        state = _read(path)
        if "coordination" in state:
            coord.require_lead(state, getattr(args, "session", None), "analysis", "dispatch",
                               "execution", "review", "final", "paused", "local", "waiting")
        if args.status not in ("paused", "stopped", "active"):
            raise ValueError("只允许暂停、停止或恢复任务")
        if state["status"] in ("blocked", "stopped", "completed") and args.status != state["status"]:
            raise ValueError(f"任务当前状态为 {state['status']}，不能转换")
        if args.status == "active" and not state["tasks"]:
            raise ValueError("尚未编排任务，不能恢复")
        if args.status == "active" and state["status"] not in ("planned", "paused", "active"):
            raise ValueError(f"任务当前状态为 {state['status']}，不能恢复")
        state["status"] = args.status
        _event(state, args.status, reason=args.reason.strip() if args.reason else "")
        _write(path, state)
    return {"ok": True, "status": state["status"], "file": str(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    def common(command):
        command.add_argument("--project", required=True, type=Path)
        command.add_argument("--id", required=True)
    def token_source(command):
        group = command.add_mutually_exclusive_group(required=True)
        group.add_argument("--token", help="一次性预留值，勿写入链接")
        group.add_argument("--token-file", type=Path, help="项目外保存一次性预留值的 UTF-8 文件")
    create = sub.add_parser("init", add_help=False)
    create.add_argument("--project", required=True, type=Path)
    create.add_argument("--id", required=True)
    create.add_argument("--objective", required=True)
    create.add_argument("--requirements")
    create.add_argument("--requirements-file", type=Path)
    create.add_argument("--constraint", action="append", default=[])
    create.add_argument("--skill", action="append", default=[])
    create.add_argument("--stop-condition", action="append", default=[])
    create.add_argument("--rounds", default=1)
    create.add_argument("--max-sessions", default=10)
    create.add_argument("--max-attempts", default=2)
    create.set_defaults(handler=init)
    begin = sub.add_parser("begin", parents=[create], help="一次性创建、规划并认领首项")
    begin.add_argument("--session", required=True)
    begin.add_argument("--tasks", type=Path)
    analyze = sub.add_parser("analyze", parents=[create], help="创建可跨会话分析的主任务")
    analyze.add_argument("--session", required=True)
    analyze.add_argument("--mode", choices=("delegated", "analysis-only", "local", "mixed"),
                         default="delegated", help="独立执行、仅分析、主会话自办或逐项指定执行者")
    create.add_argument("-h", "--help", action="help")
    arrange = sub.add_parser("plan")
    common(arrange); arrange.add_argument("--tasks", required=True, type=Path)
    arrange.add_argument("--replace", action="store_true"); arrange.set_defaults(handler=plan)
    def coordinated(name, handler, help_text):
        command = sub.add_parser(name, help=help_text)
        common(command)
        command.add_argument("--session", required=True)
        command.add_argument("--revision", required=True, help="status --verbose 的 coordination.revision")
        command.set_defaults(handler=handler)
        return command
    seal = coordinated("publish", publish, "主会话核对来源、需求与预算，发布执行计划")
    seal.add_argument("--tasks", type=Path, required=True)
    seal.add_argument("--summary", required=True)
    revise = coordinated("replan", replan, "主会话批量调整尚未执行或已搁置任务的执行者和依赖")
    revise.add_argument("--changes", type=Path, required=True, help="项目外的 UTF-8 JSON 调整数组")
    revise.add_argument("--reason", required=True)
    shape = coordinated("reshape", reshape, "拆分或合并尚未开工的任务，保留验收和依赖")
    shape.add_argument("--spec", required=True, type=Path)
    shape.add_argument("--reason", required=True)
    batch = coordinated("review-batch", review_batch, "逐项核实多个回传结果后一次提交")
    batch.add_argument("--verdicts", required=True, type=Path)
    batch.add_argument("--changes", type=Path)
    for name, handler, description in (("assign", assign, "独占预留就绪的独立执行任务"),
                                       ("start-local", start_local, "主会话开始一个就绪的自办任务")):
        command = coordinated(name, handler, description)
        command.add_argument("--task", required=True)
        command.add_argument("--defer-review", action="store_true", help="暂留待审结果，先做无依赖的就绪项")
        if name == "assign":
            command.add_argument("--token-file", type=Path, required=True)
            command.add_argument("--parallel-read", action="store_true", help="显式授权多个独立只读审查并行")
    delay = coordinated("defer", defer, "主会话复核后搁置局部阻塞，保留失败及依赖")
    delay.add_argument("--task", required=True)
    delay.add_argument("--reason", required=True)
    give_back = coordinated("release", release, "停写并将未完任务交回主会话核实，不自动重试")
    give_back.add_argument("--task", required=True)
    give_back.add_argument("--reason", required=True)
    give_back.add_argument("--next-step", required=True)
    give_back.add_argument("--previous-session", help="主会话收回已中断任务时核对原持有者")
    give_back.add_argument("--force", action="store_true", help="仅主会话核实原执行轮次已结束后使用")
    verdict = coordinated("review", review_work, "复核执行结果，验收或退回")
    verdict.add_argument("--task", required=True)
    verdict.add_argument("--decision", choices=("accept", "return"), required=True)
    verdict.add_argument("--reason", required=True)
    verdict.add_argument("--changes", type=Path, help="退回时原子调整执行者和依赖")
    recovery = coordinated("recover-lead", recover_lead, "核实旧主会话结束后接管")
    recovery.add_argument("--previous-session", required=True)
    recovery.add_argument("--reason", required=True)
    prepare = sub.add_parser("draft")
    common(prepare); prepare.add_argument("--output", type=Path); prepare.set_defaults(handler=draft)
    show = sub.add_parser("status")
    inherit = sub.add_parser("context", help="恢复本项、前置成果、历次决定和待核对输入")
    common(inherit)
    inherit.add_argument("--task", required=True)
    inherit.set_defaults(handler=context)
    overview = sub.add_parser("brief", help="只读查看主任务、当前角色、下一步及会话链接")
    common(overview)
    overview.add_argument("--wait", default=0, help="主会话只读等待一次状态变化，最多 120 秒")
    overview.set_defaults(handler=brief)
    common(show); show.add_argument("--verbose", action="store_true"); show.set_defaults(handler=status)
    upcoming = sub.add_parser("next")
    common(upcoming); upcoming.add_argument("--link", action="store_true"); upcoming.set_defaults(handler=next_task)
    offer = sub.add_parser("reserve")
    common(offer); token_source(offer); offer.add_argument("--link", action="store_true")
    offer.set_defaults(handler=reserve)
    attach = sub.add_parser("bind")
    attach.add_argument("--assignment", help="主任务派发提示中的一次性派发编号")
    common(attach); attach.add_argument("--task", required=True); token_source(attach)
    attach.add_argument("--session", required=True); attach.set_defaults(handler=bind)
    take = sub.add_parser("claim")
    link = sub.add_parser("relink", help="核实在途任务并恢复丢失的 Hook 关联")
    common(link)
    for key in ("task", "session", "turn"):
        link.add_argument("--" + key, required=True)
    link.set_defaults(handler=relink)
    review = sub.add_parser("reconcile", help="逐行复核来源与追加验收")
    common(review)
    review.add_argument("--task", required=True)
    review.add_argument("--session", required=True)
    review.add_argument("--review-file", type=Path)
    review.add_argument("--include-interrupted", action="store_true", help="补查认领前紧邻的中断轮次")
    review.add_argument("--include-handoff", type=Path, metavar="TRANSCRIPT",
                        help="接手首轮缺少来源时，用当前会话记录绝对路径核对上游未建档的普通任务")
    review.set_defaults(handler=reconcile)
    common(take); take.add_argument("--task", required=True); take.add_argument("--session", required=True); take.set_defaults(handler=claim)
    for name in ("handoff", "resume"):
        command = sub.add_parser(name, help="登记移交" if name == "handoff" else "核对已有回执后接续执行")
        common(command)
        command.add_argument("--task", required=True)
        command.add_argument("--session", required=True)
        if name == "resume":
            command.add_argument("--file", required=True, type=Path)
            command.add_argument("--sha256", required=True)
            command.add_argument("--reviewed-marker", help="仅复核旧 Stop 摘要误抄的 work 编号，须本轮用户提供原标记和路径")
        command.set_defaults(handler=transfer)
    finish = sub.add_parser("complete")
    finish.add_argument("--confirm-review")
    finish.add_argument("--revision")
    common(finish); finish.add_argument("--task", required=True); finish.add_argument("--session", required=True)
    finish.add_argument("--summary"); finish.add_argument("--summary-file", type=Path)
    finish.add_argument("--evidence"); finish.add_argument("--evidence-file", type=Path); finish.set_defaults(handler=complete)
    point = sub.add_parser("checkpoint", help="记录已验证的阶段成果和下一步，保留本任务")
    common(point)
    point.add_argument("--task", required=True)
    point.add_argument("--session", required=True)
    point.add_argument("--next-step", required=True)
    point.add_argument("--decision", help="保留有实据的决定及理由，供接续核对")
    proof = point.add_mutually_exclusive_group(required=True)
    proof.add_argument("--evidence")
    proof.add_argument("--evidence-file", type=Path)
    point.set_defaults(handler=checkpoint)
    move = sub.add_parser("transition")
    move.add_argument("--session")
    common(move); move.add_argument("--status", choices=("paused", "stopped", "active"), required=True)
    move.add_argument("--reason", default=""); move.set_defaults(handler=transition)
    retry = sub.add_parser("requeue")
    retry.add_argument("--revision")
    retry.add_argument("--changes", type=Path, help="重新入队时原子调整执行者和依赖")
    common(retry); retry.add_argument("--task", required=True); retry.add_argument("--reason", required=True)
    retry.add_argument("--session"); retry.add_argument("--force", action="store_true"); retry.set_defaults(handler=requeue)
    args = parser.parse_args()
    try:
        linked = args.action in ("begin", "analyze", "bind", "claim", "resume", "complete", "checkpoint",
                                 "publish", "replan", "reshape", "review-batch", "assign", "start-local",
                                 "defer", "release", "review", "recover-lead")
        if linked or args.action in ("handoff", "relink", "reconcile") or (
                args.action in ("requeue", "transition") and args.session):
            current = os.environ.get("CODEX_THREAD_ID", "")
            if not SESSION_ID.fullmatch(current) or args.session != current:
                raise ValueError("写入任务状态需要使用当前 Codex 会话 ID")
        result = args.handler(args)
        if linked:
            try:
                result["follow"] = _follow(args, result)
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, AttributeError):
                # The mutation is already durable. Never encourage a duplicate submission.
                result["follow"] = "unavailable"
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(json.dumps({"ok": False, "reason": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
