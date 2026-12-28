"""Pure state transitions for opt-in, single-writer coordinated missions.

The lead keeps one seat across planning and review. During an assignment the
lead is parked, so the normal handoff protocol still sees just one writer.
"""
import hashlib
import json
from pathlib import Path
import re


def phase(state):
    if state["status"] != "active":
        return state["status"]
    lead, *workers = state["tasks"]
    if not workers:
        return "analysis"
    if lead["status"] == "waiting":
        return "execution"
    if any(t["status"] == "submitted" for t in workers):
        return "review"
    if all(t["status"] == "completed" for t in workers):
        return "final"
    return "dispatch"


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
            or phase(state) not in phases):
        raise ValueError("仅限当前阶段的主会话持有者，先核对编排阶段和移交状态")
    return lead


def reserved_seats(state):
    # Before the plan is sealed keep at least one seat for execution.
    pending = sum(t["status"] in ("pending", "reserved") for t in state["tasks"])
    if "coordination" not in state:
        return pending
    return max(int(len(state["tasks"]) == 1), pending) + sum(
        bool(t.get("pending_handoff")) for t in state["tasks"])


def check_budget(state, extra=0):
    if state["session_count"] + reserved_seats(state) + extra > state["max_sessions"]:
        raise ValueError("max_sessions 不足以保留待执行任务名额")
    if state["dispatch_count"] + sum(t["status"] == "pending" for t in state["tasks"]) > state["max_sessions"]:
        raise ValueError("剩余派发次数无法覆盖待执行项，保留原记录等待复核")


def enroll(state, task, session):
    sessions = state["coordination"]["sessions"]
    if session in sessions:
        raise ValueError("主会话、执行会话和接续会话必须彼此独立")
    sessions[session] = task["id"]


def details(state, next_task, review=None):
    lead, *workers = state["tasks"]
    coord = state["coordination"]
    current = next((t for t in workers if t["status"] in
                    ("reserved", "in_progress", "submitted", "blocked")), None)
    stage = phase(state)
    transferring = next((t["id"] for t in state["tasks"] if t.get("pending_handoff")), None)
    action = {"analysis": "continue_analysis", "dispatch": "assign", "execution": "wait",
              "review": "review", "final": "verify", "blocked": "inspect"}.get(stage)
    if transferring:
        action = "resume" if stage not in ("paused", "stopped", "blocked") else None
    elif review and review.get("removed"):
        action = "inspect" if stage not in ("paused", "stopped", "completed") else None
    elif review and review.get("pending") and stage == "execution" and current and current["status"] == "reserved":
        action = "lead_reconcile"
    elif current and current["status"] == "reserved" and stage == "execution":
        action = "bind"
    elif review and (review.get("pending") or review.get("unmapped") or review.get("removed")):
        action = "reconcile" if stage in ("analysis", "dispatch", "execution", "review", "final") else None
    result = dict(phase=stage, lead=lead["owner_session"], origin=coord["origin"],
                  reserved_seats=reserved_seats(state), dispatch_remaining=state["max_sessions"] - state["dispatch_count"],
                  next_action=action, handoff_task=transferring,
                  worker=current and current["owner_session"], task=current and current["id"],
                  next_task=next_task["id"] if action == "assign" and next_task else None)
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


def brief(state, session, next_task, review, expired, coverage):
    """Compact, non-authoritative view for the current thread. No prompt or ticket data."""
    info = details(state, next_task, review)
    lead, worker = info["lead"], info["worker"]
    stage, task, handoff = info["phase"], info["task"], info["handoff_task"]
    role = "lead" if session == lead else "worker" if worker and session == worker else (
        "previous" if session in state["coordination"]["sessions"] else "observer")
    action = "read_only"
    active = stage not in ("paused", "stopped", "completed", "blocked")
    if role == "lead":
        if not active:
            action = {"paused": "inspect_pause", "blocked": "inspect"}.get(stage, "read_only")
        elif handoff:
            action = "read_only" if handoff == "lead" else "wait_for_takeover"
        elif stage != "execution":
            action = info["next_action"]
        elif worker:
            action = "wait_for_worker"
        elif info["next_action"] in ("lead_reconcile", "inspect"):
            action = info["next_action"]
        else:
            action = "inspect_delivery" if expired else "wait_for_binding"
    elif role == "worker" and active and stage == "execution" and not handoff:
        action = "execute" if info["next_action"] == "wait" else info["next_action"]
    seats = state["max_sessions"] - state["session_count"]
    return dict(ok=True, id=state["id"], role=role, phase=stage, next_action=action,
                task=task or info["next_task"], handoff_task=handoff, reservation_expired=expired,
                budget=dict(remaining=seats, reserved=info["reserved_seats"],
                            handoff_slots=max(0, seats-info["reserved_seats"]),
                            dispatch_remaining=info["dispatch_remaining"]),
                sources=dict(mode=review["mode"], pending=len(review["pending"]),
                             removed=len(review.get("removed", [])), unmapped=review.get("unmapped", [])),
                links={key: "codex://threads/" + value for key, value in
                       (("lead", lead), ("worker", worker), ("origin", info["origin"])) if value},
                threads=info["sessions"], tasks=[dict(id=t["id"], status=t["status"], attempts=t["attempts"])
                                                for t in state["tasks"]],
                coverage=coverage)


def normalized(text):
    return re.sub(r"\s+", "", text).casefold()


def check_proofs(state, task, evidence):
    lead = task is state["tasks"][0]
    if lead and phase(state) != "final":
        raise ValueError("尚未完成规划、执行和主会话审查，不能最终验收")
    required = set(range(1, len(task["acceptance"])+1) if lead else task["requirements"])
    covered = set()
    seen = {normalized(e["value"]) for t in state["tasks"] if t["status"] == "completed"
            for e in t["result"]["evidence"]}
    seen.update(normalized(e["value"]) for old in task.get("history", [])
                for e in (old.get("result") or {}).get("evidence", []) if e["status"] == "passed")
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


def park(state, task, session, token, prompt, git, now, assignment):
    lead = require_lead(state, session, "dispatch")
    if state["dispatch_count"] >= state["max_sessions"]:
        raise ValueError("派发次数已达上限，请人工复核")
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    used = state["coordination"].setdefault("issued", [])
    if len(token) < 32 or fingerprint in used:
        raise ValueError("请使用新的独立随机预留文件")
    used.append(fingerprint)
    task.update(status="reserved", reserved_at=now, reservation=fingerprint,
                assignment=dict(id=assignment, issuer=session, prompt=hashlib.sha256(prompt.encode()).hexdigest(), git=git))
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
        started_at=task["started_at"], completed_at=task["completed_at"]))
    task.pop("assignment", None)
    task.pop("submitted_git", None)
    task.update(status="pending", feedback=reason, owner_session=None, result=None,
                started_at=None, completed_at=None, reserved_at=None, reservation=None)


def withdraw_pending(state, lead):
    """Withdraw only the unbound grant in the transaction that reconciles new input."""
    reserved = [t for t in state["tasks"][1:] if t["status"] == "reserved"]
    if len(reserved) != 1 or lead["status"] != "waiting":
        raise ValueError("执行会话已绑定或预留失效，请刷新状态")
    task = reserved[0]
    assignment = task["assignment"]["id"]
    reset_attempt(state, task, "新输入已改变原派发依据，请按最新要求核对")
    lead["status"] = "in_progress"
    return task["id"], assignment


def return_work(state, task, reason):
    affected = {task["id"]}
    # A change invalidates all accepted work that depends on it, even indirectly.
    while True:
        previous = len(affected)
        affected.update(t["id"] for t in state["tasks"] if affected.intersection(t["depends_on"]))
        if len(affected) == previous:
            break
    for item in state["tasks"][1:]:
        if item["id"] in affected and item["status"] != "pending":
            reset_attempt(state, item, reason)
    check_budget(state)
    state["failure_count"] += 1
    return sorted(affected)
