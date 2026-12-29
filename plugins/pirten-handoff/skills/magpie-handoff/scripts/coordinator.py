"""Pure state transitions for opt-in, single-writer coordinated missions.

The lead keeps one seat across planning and review. During an assignment the
lead is parked, so the normal handoff protocol still sees just one writer.
"""
import hashlib
import json
from pathlib import Path
import re


ENDED_TURNS = ("completed", "interrupted", "failed")


def mode(state):
    # Schema 2 only supported separate workers.
    return state["coordination"].get("mode", "delegated")


def local(task):
    return task.get("executor") == "lead"


def executor(state, item):
    policy = mode(state)
    if policy == "analysis-only":
        raise ValueError("仅分析任务不能发布执行计划或新增执行项")
    expected = {"delegated": "worker", "local": "lead"}.get(policy)
    value = item.get("executor", expected)
    if value not in ("lead", "worker") or (policy != "mixed" and value != expected):
        raise ValueError("执行者须与模式一致，mixed 计划逐项指定 executor 为 lead 或 worker")
    return value


def dependencies(state):
    done = {t["id"] for t in state["tasks"] if t["status"] in ("completed", "skipped")}
    return {t["id"]: [dep for dep in t["depends_on"] if dep not in done]
            for t in state["tasks"] if t["status"] == "pending"}


def graph_depths(deps):
    """Peel leaves first. Validation and scheduling must also work on deep plans."""
    children = {key: [] for key in deps}
    for key, parents in deps.items():
        for parent in parents:
            if parent in children:
                children[parent].append(key)
    counts = {key: len(items) for key, items in children.items()}
    leaves = [key for key, count in counts.items() if not count]
    depths = dict.fromkeys(deps, 1)
    while leaves:
        key = leaves.pop()
        for parent in deps[key]:
            if parent in counts:
                depths[parent] = max(depths[parent], depths[key] + 1)
                counts[parent] -= 1
                if not counts[parent]:
                    leaves.append(parent)
    if any(counts.values()):
        raise ValueError("任务依赖存在循环")
    return depths, children


def schedule(deps):
    """Prefer work that unlocks a longer chain. Preserve authored order for ties."""
    depths, children = graph_depths(deps)
    ready = [dict(task=k, depth=depths[k], unlocks=[c for c in children[k] if deps[c] == [k]])
             for k, parents in deps.items() if not parents]
    return sorted(ready, key=lambda item: (-item["depth"], -len(item["unlocks"])))


def readers(state):
    return [t for t in state["tasks"][1:] if t["status"] in ("reserved", "in_progress")
            and t.get("assignment", {}).get("read_only")]


def sync_lead(state):
    """Keep the lead parked until all concurrent readers have relinquished their grants."""
    busy = any(t["status"] in ("reserved", "in_progress") for t in state["tasks"][1:])
    state["tasks"][0]["status"] = "waiting" if busy else "in_progress"
    stopped = any(t["status"] == "blocked" for t in state["tasks"][1:])
    state["status"] = "blocked" if stopped and not busy else "active"


def active_local(state):
    return next((t for t in state["tasks"][1:] if local(t) and t["status"] == "in_progress"), None)


def phase(state):
    if state["status"] != "active":
        return state["status"]
    lead, *workers = state["tasks"]
    if not workers:
        return "analysis"
    if lead["status"] == "waiting":
        return "local" if active_local(state) else "execution"
    if any(t["status"] == "submitted" for t in workers):
        return "review"
    if all(t["status"] == "completed" for t in workers):
        return "final"
    return "dispatch" if any(not deps for deps in dependencies(state).values()) else "waiting"


def revision(state, review):
    # Include status, attempts, assignment and evidence even in standalone mode.
    body = json.dumps([state, review.get("revision")], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def check_revision(state, review, expected):
    if expected != revision(state, review):
        raise ValueError("编排或输入已变化，请重新核对 status --verbose 和 coordination.revision")


def check_sources(review):
    if review["mode"] == "desktop" and (review["pending"] or review["removed"]
                                        or review["unmapped"] or not review["count"]):
        raise ValueError("须先 reconcile 核对原始输入、追加要求和未映射项")


def require_lead(state, session, *phases):
    if "coordination" not in state:
        raise ValueError("仅适用于 analyze 建立的主任务")
    lead = state["tasks"][0]
    if (lead["owner_session"] != session or lead.get("pending_handoff")
            or (active_local(state) or {}).get("pending_handoff")
            or phase(state) not in phases):
        raise ValueError("仅限当前阶段的主会话持有者，先核对编排阶段和移交状态")
    return lead


def needs_worker(task):
    return not local(task) and (task["status"] == "pending" or
                                (task["status"] == "deferred" and task["result"] is None))


def reserved_seats(state):
    if "coordination" not in state:
        return sum(t["status"] in ("pending", "reserved") for t in state["tasks"])
    pending = sum(needs_worker(t) or t["status"] == "reserved" for t in state["tasks"])
    minimum = int(len(state["tasks"]) == 1 and mode(state) == "delegated")
    return max(minimum, pending) + sum(bool(t.get("pending_handoff")) for t in state["tasks"])


def check_budget(state, extra=0):
    if state["session_count"] + reserved_seats(state) + extra > state["max_sessions"]:
        raise ValueError("max_sessions 不足以保留待执行任务名额")
    if state["dispatch_count"] + sum(map(needs_worker, state["tasks"])) > state["max_sessions"]:
        raise ValueError("剩余派发次数无法覆盖待执行项，保留原记录等待复核")


def budget(state):
    seats = state["max_sessions"] - state["session_count"]
    reserved = reserved_seats(state)
    return dict(remaining=seats, reserved=reserved, handoff_slots=max(0, seats - reserved),
                dispatch_remaining=state["max_sessions"] - state["dispatch_count"])


def enroll(state, task, session):
    sessions = state["coordination"]["sessions"]
    if session in sessions:
        raise ValueError("主会话、执行会话和接续会话必须彼此独立")
    sessions[session] = task["id"]


def details(state, next_task, review=None, worker_turns=None):
    lead, *workers = state["tasks"]
    coord = state["coordination"]
    turns = worker_turns or {}
    current = next((t for t in workers if turns.get(t["id"]) in ENDED_TURNS), None)
    if not current:
        current = next((t for status in ("reserved", "in_progress", "blocked", "submitted")
                        for t in workers if t["status"] == status), None)
    worker_turn = turns.get(current["id"]) if current else None
    stage = phase(state)
    deps = dependencies(state)
    ready = [key for key, missing in deps.items() if not missing]
    start = "start_local" if next_task and local(next_task) else "assign"
    transferring = next((t["id"] for t in state["tasks"] if t.get("pending_handoff")), None)
    group = readers(state)
    participants = [dict(task=t["id"], session=t["owner_session"], status=t["status"], turn=turns.get(t["id"]),
                         transferring=bool(t.get("pending_handoff"))) for t in group]
    action = {"analysis": "continue_analysis", "dispatch": start, "execution": "wait",
              "local": "execute", "waiting": "inspect_deferred",
              "review": "review", "final": "verify", "blocked": "inspect"}.get(stage)
    if transferring:
        action = "resume" if stage not in ("paused", "stopped", "blocked") else None
    elif stage == "execution" and worker_turn in ENDED_TURNS:
        action = "inspect_worker"
    elif stage == "execution" and group and any(t["status"] == "blocked" for t in workers):
        action = "drain_readers"
    elif stage == "blocked" and current and (current.get("result") or {}).get("interruption"):
        action = "inspect_return"
    elif review and review.get("removed"):
        action = "inspect" if stage not in ("paused", "stopped", "completed") else None
    elif review and review.get("pending") and stage == "execution" and current and current["status"] == "reserved":
        action = "inspect_delivery" if len(group) > 1 else "lead_reconcile"
    elif current and current["status"] == "reserved" and stage == "execution":
        action = "bind"
    elif review and (review.get("pending") or review.get("unmapped") or review.get("removed")):
        if stage in ("analysis", "dispatch", "execution", "review", "final", "local", "waiting"):
            action = "reconcile"
    result = dict(phase=stage, mode=mode(state), lead=lead["owner_session"], origin=coord["origin"],
                  readers=participants, blocked_tasks=[t["id"] for t in workers if t["status"] == "blocked"],
                  results=[dict(task=t["id"], status=t["status"], attempt=t["attempts"], session=t["owner_session"])
                           for t in workers if t["status"] in ("submitted", "completed", "blocked", "deferred")],
                  ready_tasks=ready, schedule=schedule(deps),
                  waiting_on={key: value for key, value in deps.items() if value},
                  submitted_tasks=[t["id"] for t in workers if t["status"] == "submitted"],
                  deferred_tasks=[t["id"] for t in workers if t["status"] == "deferred"],
                  reserved_seats=reserved_seats(state), dispatch_remaining=state["max_sessions"] - state["dispatch_count"],
                  next_action=action, handoff_task=transferring,
                  worker=current["owner_session"] if current and not local(current) else None,
                  worker_turn=worker_turn,
                  task=current and current["id"],
                  next_task=next_task["id"] if action in ("assign", "start_local") and next_task else None)
    if review is not None:
        result.update(revision=revision(state, review), plan_summary=coord.get("plan_summary"),
                      sessions=[dict(id=key, task=value, link=f"codex://threads/{key}")
                                for key, value in coord["sessions"].items()])
    return result


def check_plan(tasks, labels, scope):
    covered = set()
    for task in tasks:
        ids = task.get("requirements")
        if (task["id"] == "lead" or not isinstance(ids, list) or not ids
                or any(type(n) is not int or not 1 <= n <= len(labels) for n in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("lead 是保留编号，每个执行任务须明确列出有效且不重复的 requirements")
        scopes = {scope(item) for item in task["acceptance"]}
        if any(scope(labels[n-1]) and scope(labels[n-1]) not in scopes for n in ids):
            raise ValueError("执行任务的验收环境须与对应原始要求一致")
        covered.update(ids)
    missing = sorted(set(range(1, len(labels)+1)) - covered)
    if missing:
        raise ValueError(f"计划缺少原始需求 {missing}")


def brief(state, session, next_task, review, expired, coverage, worker_turns=None):
    """Compact, non-authoritative view for the current thread. No prompt or ticket data."""
    info = details(state, next_task, review, worker_turns)
    lead, worker = info["lead"], info["worker"]
    stage, task, handoff = info["phase"], info["task"], info["handoff_task"]
    mine = next((r for r in info["readers"] if session and r["session"] == session), None)
    if mine:
        worker, task = session, mine["task"]
    role = "lead" if session == lead else "worker" if worker and session == worker else (
        "previous" if session in state["coordination"]["sessions"] else "observer")
    action = "read_only"
    active = stage not in ("paused", "stopped", "completed", "blocked")
    if role == "lead":
        if not active:
            action = {"paused": "inspect_pause", "blocked": info["next_action"]}.get(stage, "read_only")
        elif handoff:
            action = "wait_for_takeover" if stage == "execution" else "read_only"
        elif stage != "execution":
            action = info["next_action"]
        elif info["next_action"] == "drain_readers":
            action = "drain_readers"
        elif worker:
            action = "inspect_worker" if info["next_action"] == "inspect_worker" else "wait_for_worker"
        elif info["next_action"] in ("lead_reconcile", "inspect", "inspect_delivery"):
            action = info["next_action"]
        else:
            action = "inspect_delivery" if expired else "wait_for_binding"
    elif mine and active and not mine["transferring"]:
        action = ("release" if info["blocked_tasks"] else "inspect" if review.get("removed") else
                  "reconcile" if review["pending"] else "execute_read_only")
    elif role == "worker" and active and stage == "execution" and not handoff:
        action = "execute" if info["next_action"] == "wait" else info["next_action"]
    return dict(ok=True, id=state["id"], role=role, phase=stage, mode=info["mode"], next_action=action,
                readers=info["readers"], results=info["results"], blocked_tasks=info["blocked_tasks"],
                ready_tasks=info["ready_tasks"], schedule=info["schedule"], waiting_on=info["waiting_on"],
                submitted_tasks=info["submitted_tasks"], deferred_tasks=info["deferred_tasks"],
                task=task or info["next_task"], handoff_task=handoff, reservation_expired=expired,
                worker_turn=mine["turn"] if mine else info["worker_turn"],
                budget=budget(state),
                sources=dict(mode=review["mode"], pending=len(review["pending"]),
                             removed=len(review.get("removed", [])), unmapped=review.get("unmapped", [])),
                links={key: "codex://threads/" + value for key, value in
                       (("lead", lead), ("worker", worker), ("origin", info["origin"])) if value},
                threads=info["sessions"],
                tasks=[dict(id=t["id"], status=t["status"], attempts=t["attempts"],
                            executor=t.get("executor", "lead" if t is state["tasks"][0] else "worker"))
                       for t in state["tasks"]],
                coverage=coverage)


def normalized(text):
    return re.sub(r"\s+", "", text).casefold()


def previous_observations(task, include_current=False):
    """Keep retired attempts and intermediate findings out of independent verdicts."""
    seen = set()
    for point in task.get("checkpoints", []):
        if include_current or point["attempt"] != task["attempts"]:
            seen.update(normalized(p["value"]) for p in point["evidence"])
    for record in [*task.get("history", []), *([task] if include_current else [])]:
        if record.get("review"):
            seen.add(normalized(record["review"]["reason"]))
        if record.get("result"):
            seen.add(normalized(record["result"]["summary"]))
            seen.update(normalized(p["value"]) for p in record["result"]["evidence"])
    return seen


def check_proofs(state, task, evidence):
    lead = task is state["tasks"][0]
    analysis = mode(state) == "analysis-only" and phase(state) == "analysis"
    if lead and not analysis and phase(state) != "final":
        raise ValueError("尚未完成规划、执行和主会话审查，不能最终验收")
    if analysis and any(p.get("scope") != "review" for p in evidence):
        raise ValueError("仅分析任务只接受 review 范围的证据")
    required = set(range(1, len(task["acceptance"])+1) if lead else task["requirements"])
    covered = set()
    seen = {normalized(e["value"]) for t in state["tasks"] if t["status"] in ("completed", "submitted")
            for e in t["result"]["evidence"]}
    seen.update(previous_observations(task))
    if lead:
        for item in state["tasks"][1:]:
            seen.update(previous_observations(item, include_current=True))
    seen.update(normalized(text) for text in task["acceptance"])
    for proof in evidence:
        ids = proof.get("requirements", [])
        value = normalized(proof["value"])
        if (len(proof.get("covers", [])) != 1 or len(ids) > 1 or not set(ids) <= required
                or (lead and proof["covers"] != ids) or len(value) < 6
                or value in seen or not proof.get("scope")):
            raise ValueError("逐项提供独立证据、scope 和对应的 covers、requirements，主会话须单独复验")
        covered.update(ids)
        seen.add(value)
    if required - covered:
        raise ValueError(f"缺少分配的需求证据 {sorted(required - covered)}")


def park(state, task, session, token, prompt, git, now, assignment, read_only=False):
    lead = require_lead(state, session, "dispatch", "review", *(["execution"] if read_only else []))
    if state["dispatch_count"] >= state["max_sessions"]:
        raise ValueError("派发次数已达上限，请人工复核")
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    used = state["coordination"].setdefault("issued", [])
    if len(token) < 32 or fingerprint in used:
        raise ValueError("请使用新的独立随机预留文件")
    used.append(fingerprint)
    task.update(status="reserved", reserved_at=now, reservation=fingerprint,
                assignment=dict(id=assignment, issuer=session, prompt=hashlib.sha256(prompt.encode()).hexdigest(), git=git))
    if read_only:
        task["assignment"]["read_only"] = True
    lead["status"] = "waiting"
    state["dispatch_count"] += 1


def verify_binding(state, task, args, token, git, expired):
    if (phase(state) != "execution" or task["status"] != "reserved" or expired
            or args.assignment != task["assignment"]["id"]
            or not args.token_file or task["reservation"] != hashlib.sha256(token.encode()).hexdigest()
            or task["assignment"]["git"] != git):
        raise ValueError("派发凭据、时效或项目状态不匹配，须回到主会话复核")
    enroll(state, task, args.session)


def verified_worker(state, root, project, issuer, target, prompt):
    """Match the actual active binding, never the latest task or an old attempt."""
    if ("coordination" not in state or not Path(state["project"]).samefile(project)
            or not Path(state["coordination"]["root"]).samefile(root) or phase(state) != "execution"
            or state["coordination"]["sessions"].get(issuer) != "lead"):
        return False
    return any(t["status"] == "in_progress" and t["owner_session"] == target
               and t["assignment"]["issuer"] == issuer
               and t["assignment"]["prompt"] == hashlib.sha256(prompt.encode()).hexdigest()
               for t in state["tasks"][1:])


def reset_attempt(state, task, reason):
    if task["attempts"] >= state["max_attempts"]:
        raise ValueError("已达到 max_attempts，禁止继续自动返工")
    task.setdefault("history", []).append(dict(
        attempt=task["attempts"], session=task["owner_session"], status=task["status"],
        result=task["result"], review=task.pop("review", None), reason=reason,
        deferred_reason=task.pop("deferred_reason", None),
        started_at=task["started_at"], completed_at=task["completed_at"]))
    task.pop("assignment", None)
    task.pop("submitted_git", None)
    task.pop("verified_files", None)
    task.update(status="pending", feedback=reason, owner_session=None, result=None,
                started_at=None, completed_at=None, reserved_at=None, reservation=None)


def withdraw_pending(state, lead):
    """Withdraw only the unbound grant in the transaction that reconciles new input."""
    reserved = [t for t in state["tasks"][1:] if t["status"] == "reserved"]
    if (len(reserved) != 1 or lead["status"] != "waiting"
            or any(t["status"] in ("in_progress", "blocked") for t in state["tasks"][1:])):
        raise ValueError("执行会话已绑定或预留失效，请刷新状态")
    task = reserved[0]
    assignment = task["assignment"]["id"]
    reset_attempt(state, task, "新输入已改变原派发依据，请按最新要求核对")
    lead["status"] = "in_progress"
    return task["id"], assignment


def reopen_branches(state, reasons):
    """Invalidate the union once, even if the same input corrects both ends of an edge."""
    affected = set(reasons)
    # A change invalidates all accepted work that depends on it, even indirectly.
    while True:
        previous = len(affected)
        affected.update(t["id"] for t in state["tasks"] if affected.intersection(t["depends_on"]))
        if len(affected) == previous:
            break
    for item in state["tasks"][1:]:
        if item["id"] in affected and item["status"] in ("completed", "submitted"):
            reason = reasons.get(item["id"]) or (next(iter(reasons.values())) if len(reasons) == 1
                                                 else "上游要求已变化，请按最新计划复核")
            reset_attempt(state, item, reason)
    state["failure_count"] += 1
    return sorted(affected)


def change_plan(state, changes):
    """Only edit routing. The caller checks the final graph and budget before persisting."""
    if not isinstance(changes, list) or not changes:
        raise ValueError("changes 必须是非空调整数组")
    tasks = {t["id"]: t for t in state["tasks"][1:]}
    diffs, seen = [], set()
    for change in changes:
        if not isinstance(change, dict) or set(change) - {"task", "executor", "depends_on"}:
            raise ValueError("仅允许按 task 调整 executor 或 depends_on")
        key = change.get("task")
        task = tasks.get(key)
        if key in seen or not task or task["status"] not in ("pending", "deferred"):
            raise ValueError("每个待执行或搁置的执行项只能调整一次")
        seen.add(key)
        before = dict(executor=task.get("executor", "worker"), depends_on=task["depends_on"])
        after = dict(before)
        if "executor" in change:
            after["executor"] = executor(state, change)
        if "depends_on" in change:
            deps = change["depends_on"]
            if (not isinstance(deps, list) or any(not isinstance(d, str) or d not in tasks for d in deps)
                    or len(set(deps)) != len(deps)):
                raise ValueError("depends_on 须列出互不重复的执行项完整编号")
            if task["round"] > 1 and f"{task['base_id']}@r{task['round']-1}" not in deps:
                raise ValueError("重复任务必须依赖其上一轮")
            if set(deps) != set(before["depends_on"]):
                after["depends_on"] = list(deps)
        if before == after:
            raise ValueError("调整未改变任务的执行者或依赖")
        task.update(after)
        diffs.append(dict(task=key, before=before, after=after))
    return diffs
