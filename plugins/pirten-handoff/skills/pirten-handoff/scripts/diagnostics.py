"""Read-only snapshot of a single project's counters and a fresh Desktop host."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import threading
import time

PLUGIN_ID = "pirten-handoff@handoff-local"
EVENTS = ("UserPromptSubmit", "PostModelRequest", "PostToolUse", "SubagentStart", "SubagentStop", "Stop")


def write_query(stream, method, number, params):
    """Keep the only App Server write path incapable of starting a turn."""
    if method not in ("initialize", "initialized", "hooks/list"):
        raise ValueError("宿主诊断只允许初始化和查询 Hook 列表")
    item = dict(method=method, params=params)
    if number:
        item["id"] = number
    stream.write(json.dumps(item).encode() + b"\n")
    stream.flush()


def inspect_host(exe, cwd, home):
    """Query supported hooks/list. Never derive trust from hashes or edit the registry."""
    exe = Path(exe).resolve(strict=True)
    process = subprocess.Popen([str(exe), "app-server", "--stdio"], cwd=cwd,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    responses = queue.Queue()
    deadline = time.monotonic() + 14

    def listen():
        for line in process.stdout:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item.get("id") is not None:
                responses.put(item)
        responses.put(None)

    def send(method, number=None, **params):
        write_query(process.stdin, method, number, params)
        if number:
            while True:
                reply = responses.get(timeout=max(0, deadline - time.monotonic()))
                if not reply or "error" in reply:
                    raise ValueError("宿主未返回有效结果")
                if reply.get("id") == number:
                    return reply["result"]

    reader = threading.Thread(target=listen, daemon=True)
    reader.start()
    try:
        hello = send("initialize", 1, clientInfo=dict(name="Codex Desktop", version="0.1.0"),
                     capabilities=dict(experimentalApi=True))
        if not Path(hello["codexHome"]).samefile(home):
            raise ValueError("宿主使用了不同的 CODEX_HOME")
        send("initialized")
        result = send("hooks/list", 2, cwds=[str(cwd)])["data"][0]
        by_name = {}
        for hook in result["hooks"]:
            if hook.get("pluginId") != PLUGIN_ID:
                continue
            source = Path(hook["sourcePath"])
            name = hook["eventName"]
            by_name[name[0].upper()+name[1:]] = dict(
                enabled=hook["enabled"], trust=hook["trustStatus"], version=source.parents[1].name,
                source=str(source), script_exists=(source.parent / "handoff.py").is_file())
        return by_name, len(result["errors"])
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=3)
        reader.join(timeout=1)
        process.stdout.close()


def mission_info(home, cwd, session, ref):
    path = Path(__file__).resolve().with_name("mission.py")
    spec = importlib.util.spec_from_file_location("diagnostic_mission", path)
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    info = controller.progress(home, cwd, session, ref)
    if info.get("reason") in ("invalid_mission", "wrong_project", "busy"):
        return info
    project = (cwd / ref["repo"]).resolve(strict=True)
    if not project.is_relative_to(cwd):
        return dict(reason="wrong_project")
    state = controller._read(controller._path(project, ref["id"], home))
    if "coordination" in state:
        info["coordination"] = controller.coord.details(state, controller._next_task(state))
    info.update(status=state["status"], remaining=state["max_sessions"] - state["session_count"],
                unfinished=[dict(id=t["id"], status=t["status"]) for t in state["tasks"]
                            if t["status"] not in ("skipped", "completed")])
    return info


def blockers(result, state, turn, task):
    reasons = []
    if result["auto_handoff"] == "off":
        reasons.append("policy_off")
    if not turn or turn not in (state.get("user_turn"), state.get("delegated_turn"), state.get("recovered_turn")):
        reasons.append("unverified_turn")
    if turn and not (state.get("user_model") or state.get("delegated_model") or state.get("recovered_model")):
        reasons.append("plan_or_missing_model")
    if state.get("hard_stop") or result.get("hard_stop"):
        reasons.append("quota")
    if result.get("route_incomplete"):
        reasons.append("route_incomplete")
    if state.get("disable_auto"):
        reasons.append("disabled")
    for flag in ("offer_context_changed", "delivery_input_changed"):
        if state.get(flag):
            reasons.append(flag)
    if state.get("active_subagents"):
        reasons.append("active_subagents")
    for key in ("failed_turn", "pause_turn", "mute", "follow_conflict"):
        if turn and state.get(key) == turn:
            reasons.append(key)
    if task:
        if task.get("reason"):
            reasons.append(task["reason"])
        elif task["handoff_slots"] < 1:
            reasons.append("max_sessions")
        elif task.get("fresh") is False:
            reasons.append("checkpoint_required")
    if state.get("handoff_depth", 0) >= 2 and not (task and state.get("earned_seq")):
        reasons.append("chain_without_progress")
    if state.get("auto_offered"):
        reasons.append(result["handoff_state"])
        if result["handoff_state"] in ("offered", "offered_stop") and state["auto_offered"] != turn:
            reasons.append("offer_turn_changed")
    elif turn and state.get("asked") == turn:
        reasons.append("already_alerted")
    if not result["due"]:
        reasons.append("below_threshold")
    return reasons


def report(result, home, folder, receipt_owner, host=None, advice=None):
    cwd = Path.cwd().resolve()
    cache = home / "plugins/cache/handoff-local/pirten-handoff"
    installed = sorted((v.name for v in cache.glob("*") if re.fullmatch(r"\d+\.\d+\.\d+", v.name)
                        and (v / ".codex-plugin/plugin.json").is_file()), key=lambda v:tuple(map(int,v.split("."))))
    manifest = Path(__file__).resolve().parents[3] / ".codex-plugin/plugin.json"
    result.update(cached_versions=installed, installed_version=installed[-1] if installed else None,
                  cli_version=json.loads(manifest.read_bytes())["version"] if manifest.exists() else None)
    state, observed, fresh = {}, {}, {}
    if result["observed"]:
        path = Path(result["counter"])
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            state = json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='hook_runs'").fetchone():
                for name, version, turn, count, utc, model, mode in db.execute("SELECT * FROM hook_runs"):
                    observed[name] = dict(last_version=version, runs=count, last_utc=utc, turn=turn,
                                          model=model, mode=mode)
    latest = max(observed.values(), key=lambda x:x["last_utc"], default={})
    result.update(runtime_version=latest.get("last_version"),
                  user_submissions=observed.get("UserPromptSubmit", {}).get("runs"),
                  submissions_scope="observed_since_0.6", host_probe="not_requested")
    if host:
        try:
            fresh, errors = inspect_host(host, cwd, home)
            result.update(host_probe="fresh_process", host_errors=errors)
        except (KeyError, ValueError, OSError, IndexError, TypeError, subprocess.TimeoutExpired, queue.Empty) as e:
            result["host_probe"] = type(e).__name__
    hooks = {}
    for name in EVENTS:
        hooks[name] = dict(enabled=None, trust="unknown", runs=None, last_version=None)
        hooks[name].update(fresh.get(name, {}))
        hooks[name].update(observed.get(name, {}))
        hooks[name]["logged_failures"] = (result.get("hook_failure_counts", {}).get(name, 0)
                                          if "logged_hook_failures" in result else None)
    result["hooks"] = hooks
    result["host_ready"] = (result.get("host_errors") == 0 and set(fresh) == set(EVENTS) and
                            all(h.get("trust") == "trusted" and h.get("enabled") and h.get("script_exists")
                               and h.get("version") == result["installed_version"] for h in hooks.values()) if host else None
                            )
    version = result["runtime_version"]
    result["lifecycle"] = ("runtime_unobserved" if not version else
                           "version_mismatch" if version != result["installed_version"] else "current")
    result["version_check"] = dict(runtime=version, installed=result["installed_version"],
                                    status=result["lifecycle"],
                                    action=("reload_host" if result["lifecycle"] == "version_mismatch"
                                            else "observe_natural_event" if result["lifecycle"] == "runtime_unobserved"
                                            else "none"))
    result["stop_remaining"] = max(0, result["stop_limit"] - result["stop_passes"])
    result["due"] = bool(result.get("hard_stop") or not result["requests_remaining"] or not result["tokens_remaining"])
    floor = max(state.get("last_during_request") or 0, state.get("during_floor", 0))
    root_count = max(result.get("route_requests", 0), (result.get("identified_hook_requests") or 0)
                     - state.get("subagent_n", 0))
    result.update(during_sent=result.get("during_sent", []), root_requests=root_count)
    result["next_during_request"] = next((n for n in result["during_requests"]
        if floor < n < result["request_threshold"] and n >= root_count), None
        ) if not result["due"] and result["continue_during"] != "off" else None
    result["during_count"] = len(result["during_sent"])
    result["during_past_unsent"] = [n for n in result["during_requests"] if n < root_count
                                    and n not in result["during_sent"]] if result["continue_during"] != "off" else []
    result["during_trigger"] = "PostToolUse at exact root count before handoff"
    result["last_failure"] = {k:v for k,v in state.get("last_failure", {}).items() if k != "request_hash"} or None
    if not result["last_failure"] and state.get("failed_turn"):
        result["last_failure"] = dict(turn=state["failed_turn"], reason="legacy_unknown", recovery="blocked")
    result["intake"] = state.get("intake")
    result["source_thread"] = state.get("delegated_from") or folder.name
    result["handoff_depth"] = state.get("handoff_depth", 0)
    # A middle thread can have a verified inbound receipt while its next
    # delivery is still pending. Never treat the thread as its own next target.
    inbound = bool(state.get("delegated_from"))
    outgoing = bool(state.get("auto_offered") or state.get("reserved_note") or state.get("target_thread"))
    result["incoming_takeover"] = "verified" if inbound else None
    result["target_thread"] = state.get("target_thread") or (folder.name if inbound and not outgoing else None)
    result["takeover"] = "verified" if inbound and not outgoing else "unconfirmed"
    note = state.get("reserved_note", "")
    if note:
        try:
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.md", note):
                raise ValueError("无效交接编号")
            owner = receipt_owner(folder / note)
            if owner:
                if not result["target_thread"]:
                    result["takeover"] = "pending_confirmation"
                else:
                    result["takeover"] = "claimed" if owner == result["target_thread"] else "receipt_mismatch"
        except (OSError, ValueError, RuntimeError):
            result["takeover"] = "receipt_mismatch"
    ref = state.get("follow")
    info = mission_info(home, cwd, folder.name, ref) if ref else None
    result["mission_detail"] = info
    if advice and "tokens" in state:
        result["budget"] = advice(dict(state, n=result["requests"]), result["request_threshold"],
                                  result["token_threshold"], (info or {}).get("outstanding", 1))
    result["recovered_turn"] = state.get("recovered_turn")
    turn = state.get("user_turn") or state.get("delegated_turn") or state.get("root_turn") or state.get("recovered_turn")
    failure = result["last_failure"]
    result["failure_scope"] = (None if not failure else "unknown" if not turn or not failure.get("turn")
                               else "current" if failure["turn"] == turn else "historical")
    reasons = blockers(result, state, turn, info)
    if result["takeover"] == "receipt_mismatch":
        reasons.append("receipt_mismatch")
    if "offer_model" in state and (not state["offer_model"] or state.get("user_model") != state["offer_model"]):
        reasons.append("offer_model_changed")
    if result["host_ready"] is False:
        reasons.append("host_not_ready")
    if result["lifecycle"] == "version_mismatch":
        reasons.append("reload_required")
    if not observed and not state.get("recovered_turn"):
        reasons.append("runtime_unobserved")
    if latest and (latest.get("turn") != turn or latest.get("mode") == "plan"
                   or latest.get("model") != (state.get("user_model") or state.get("delegated_model"))):
        reasons.append("turn_or_model_mismatch")
    result["auto_blockers"] = reasons
    result["auto_eligible"] = not reasons
    result["stop_blockers"] = [k for k in reasons if k not in ("policy_off", "disabled", "below_threshold",
                                                               "max_sessions") or (k == "max_sessions" and
                                                               (info or {}).get("reason") == "max_sessions")]
    if result["due"]:
        result["stop_blockers"].append("handoff_priority")
    if not result["stop_remaining"]:
        result["stop_blockers"].append("limit_or_disabled")
    if result.get("stop_reason") and result["stop_reason"] != "continued":
        result["stop_blockers"].append(result["stop_reason"])
    result["stop_blockers"] = list(dict.fromkeys(result["stop_blockers"]))
    result["recovery_action"] = ("review_/hooks" if result["host_ready"] is False else
        "load_fresh_session_and_verify_events" if result["lifecycle"] != "current" else
        "check_latest_failure" if "failed_turn" in reasons else
        "inspect_interrupted_route" if "route_incomplete" in reasons else None)


CORE_EVENTS = ("UserPromptSubmit", "PostModelRequest", "PostToolUse")


def transition(result, baseline, growth, issues):
    """Require fresh, coherent evidence from a later user turn in this very session."""
    hooks = result["hooks"]
    submit = hooks["UserPromptSubmit"]
    turn = submit.get("turn")
    installed = result["installed_version"]
    previous = (baseline or {}).get("hooks", {}).get("UserPromptSubmit", {}).get("turn")
    pending = []
    for name in CORE_EVENTS:
        event = hooks[name]
        if (not turn or not installed or event.get("last_version") != installed
                or event.get("turn") != turn or not submit.get("model")
                or event.get("model") != submit["model"] or not event.get("runs")
                or (growth and growth["runs"][name] <= 0)):
            pending.append(name)
    if "version_mismatch" in issues or "new_hook_failures" in issues or "counter_regressed" in issues:
        status = "degraded"
    elif not previous or previous == turn:
        status = "awaiting_next_turn" if previous else "baseline_required"
    elif pending or result.get("user_turn") != turn:
        status = "incomplete"
    elif (result["host_ready"] is not True or result.get("logged_hook_failures") is None
          or growth.get("identified_root", 0) <= 0 or not baseline.get("runtime_version")
          or result.get("runtime_version") != installed
          or baseline.get("logged_hook_failures") != result["logged_hook_failures"]
          or "unrecovered_hook" in issues or "no_model_event_after_failure" in issues):
        status = "unverified"
    else:
        status = "verified"
    return dict(status=status, previous_turn=previous, turn=turn, pending=pending)


def doctor(result, folder, baseline=None, expected=None):
    """Compare independent observations. Never fill in a missing Hook from a route."""
    hooks = result["hooks"]
    runs = {key: value["runs"] or 0 for key, value in hooks.items()}
    routes = result.get("route_requests", 0)
    seen = result.get("identified_hook_requests")
    root = None if seen is None else max(0, seen - result.get("subagent_requests", 0))
    gap = None if root is None else routes - root
    failures = result.get("logged_hook_failures")
    sample = dict(thread=folder.name, directory=str(folder), routes=routes, runs=runs,
                  failures=failures, identified_root=root)
    issues, actions = [], []
    growth = prior = None
    if baseline:
        prior = json.loads(baseline.read_text(encoding="utf-8-sig"))
        old = prior["health"]["sample"]
        if old["thread"] != folder.name or old["directory"] != str(folder):
            raise ValueError("只能对比同一项目、同一会话的 doctor 结果")
        growth = dict(routes=routes-old["routes"], runs={k:runs[k]-old["runs"][k] for k in EVENTS})
        if min(growth["routes"], *growth["runs"].values()) < 0:
            issues.append("counter_regressed")
        if growth["routes"] > 0 and not growth["runs"]["PostModelRequest"]:
            issues.append("model_hook_stalled")
        if failures is not None and old["failures"] is not None and failures > old["failures"]:
            issues.append("new_hook_failures")
        if failures is not None and old["failures"] is not None and failures < old["failures"]:
            issues.append("failure_history_truncated")
        if root is not None and old.get("identified_root") is not None:
            growth["identified_root"] = root - old["identified_root"]
            if growth["identified_root"] < 0:
                issues.append("counter_regressed")
            elif growth["routes"] > 0 and not growth["identified_root"]:
                issues.append("no_new_identified_request")
    if result["host_ready"] is False:
        issues.append("host_not_ready")
        actions.append("核对来源、路径和内容，再在官方 /hooks 逐项审阅并重新检查 --host")
    if result["lifecycle"] != "current":
        issues.append(result["lifecycle"])
    if failures and (not hooks["PostModelRequest"].get("last_utc") or
                     hooks["PostModelRequest"]["last_utc"] <= result["last_hook_failure_utc"]):
        issues.append("no_model_event_after_failure")
    unresolved = [name for name, when in result.get("last_failures_utc", {}).items()
                  if name in CORE_EVENTS and (hooks[name].get("last_utc") or "") <= when]
    if unresolved:
        issues.append("unrecovered_hook")
        actions.append("按事件核对失败后同类自然回调。提交缺失时用 read_thread 核实原话并保留手动接续")
    if gap and gap > 0:
        issues.append("route_ahead_of_identified")
    if result.get("route_incomplete"):
        issues.append("route_incomplete")
        actions.append("最新主会话路由异常，核对原轮次、交接回执和实际文件。不能据此重发或确认完成")
    if expected and result.get("mission") != expected:
        issues.append("mission_link_missing" if not result.get("mission") else "mission_link_conflict")
        actions.append("用 mission.py status --verbose 核对所有者和当前轮次，缺失时用 relink，冲突时停止")
    if (result.get("mission_detail") or {}).get("reason") in ("wrong_project", "invalid_mission", "busy"):
        issues.append("mission_unavailable")
    if not result.get("user_turn") and not result.get("delegated_turn") and not result.get("recovered_turn"):
        issues.append("missing_submission_or_delegation")
    if issues:
        actions.append("保留原会话、计数和回执。对比下一次自然业务事件，切勿补造提交或重发派发")
    if result["lifecycle"] != "current" or "model_hook_stalled" in issues or "new_hook_failures" in issues:
        actions.append("先核对在途任务并保存进展，等相关任务停写后重载宿主，再对照运行版本及事件增量")
        if result["due"] and result.get("mission") and result["handoff_state"] == "idle":
            actions.append("仅当前受信首轮可预览 recover，核实真实进展和授权后才可 --offer")
    check = transition(result, prior, growth, issues)
    if check["status"] == "incomplete":
        issues.append("incomplete_turn")
    result["health"] = dict(sample=sample, growth=growth, issues=issues, actions=actions,
                            cross_turn=check, unrecovered_hooks=unresolved,
                            routes_minus_identified_root=gap, missing_events=[k for k in EVENTS if not runs[k]])
    for issue in issues:
        if issue in ("mission_link_missing", "mission_link_conflict", "mission_unavailable",
                     "model_hook_stalled", "counter_regressed", "new_hook_failures", "no_model_event_after_failure",
                     "incomplete_turn", "unrecovered_hook", "no_new_identified_request"):
            result["auto_blockers"].append(issue)
            result["stop_blockers"].append(issue)
            result["auto_eligible"] = False
    result["stop_blockers"] = list(dict.fromkeys(result["stop_blockers"]))
    if result.get("stop_reason") == "reload_required" and result["lifecycle"] == "current":
        result["auto_eligible"] = False
        result["auto_blockers"].append("reload_required")
        result["recovery_action"] = "verify_reloaded_turn"
    if not result["auto_eligible"] and not result.get("recovery_action") and unresolved:
        result["recovery_action"] = "preserve_progress_and_reload"
