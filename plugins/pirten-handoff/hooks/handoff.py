"""Local Windows Codex Desktop hook. Only the app can submit a chat."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/pirten-handoff/scripts"))
from relay import (CONTEXT_FIELDS, FIELDS, OPTIONAL_FIELDS, ID, PIRTEN_MODEL,
                   continuation_limits, desktop_path, during_scope,
                   auto_scope, continuation_settings, counter_path, limit_error, new_chat,
                   new_chat_from_thread, project_dir, ensure_external_state, reconcile_routes, save,
                   thresholds, usage_stats, verified_delegation, pirten_route, route_incomplete)
from mission import progress
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime import (VERSION, record_event, observe, confirm_progress, ordinary, superseded,
                     superseding_version, UNFINISHED)

REQUESTS, TOKENS = thresholds()
ARM = "允许 Pirten 在本会话自动新建对话并发送一次交接摘要"
DISARM = "取消 Pirten 自动交接"
MANUAL = "立即生成 Pirten 交接"
TITLE = "## Pirten 交接摘要"
CONTINUE_REQUEST = re.compile(r"(?:请)?(?:完美[的地]?|(?:进行)?深度思考后)?继续(?:下去|下一步|这个对话)?")
THREAD_LINK = re.compile(r"codex://threads/" + ID.pattern)
PAUSE_REQUEST = re.compile(r"^(?:请|先|现在|立即|暂时|就|到这)*(?:暂停|停止|停下|别继续|不要继续|不用继续|取消|别动|等我|先别|stop\b)", re.I)
STOP_MESSAGE = re.compile(
    r"等待(?:用户|你|您)|权限不足|无法继续|没有(?:新的?|有效)?进展|需要人工|待(?:决定|授权|确认)|"
    r"\b(?:no progress|permission denied|budget exhausted|waiting for user)\b|需(?:要)?(?:用户|你|您)(?:决定|确认|选择|授权|提供|批准|操作)|"
    r"请(?:你|您)?(?:确认|选择|决定|授权|批准)|(?:已|先行|暂时)(?:暂停|停止|阻塞)|"
    r"全部完成|已完成全部|所有任务已完成|没有(?:剩余|未完成)|无需继续|预算(?:已)?耗尽|"
    r"已(?:全部)?完成(?:本次全部|任务(?![一二三四五六七八九十\d]|的第)|所有|原始|全部|验收)|已交付|待用户|请先(?:决定|授权|确认)|"
    r"^(?:已完成|完成|暂停|停止|已结束|done|completed)[。.!！\s]*$|"
    r"\b(?:awaiting (?:your |user )?(?:approval|input)|blocked|all tasks (?:are )?complete)\b", re.I)


def identify(event, home, data):
    name = event.get("hook_event_name")
    agent = event.get("agent_id")
    child = bool(agent or event.get("agent_type"))
    if child and name not in ("PostModelRequest", "SubagentStart", "SubagentStop"):
        return
    if name in ("SubagentStart", "SubagentStop") and not agent:
        return
    model = event.get("model") or ""
    if not PIRTEN_MODEL.fullmatch(model) or event.get("model_provider", "magpie") != "magpie":
        return
    if not ID.fullmatch(event.get("turn_id") or "") or not event.get("transcript_path"):
        return
    path = desktop_path(event["transcript_path"])
    if not path.is_relative_to(home / "sessions"):
        return
    with path.open("rb") as source:
        record = json.loads(source.readline())
    meta = record["payload"]
    tid = meta["id"]
    session = meta.get("session_id") or tid
    if (record["type"] != "session_meta" or not ID.fullmatch(tid) or not ID.fullmatch(session)
            or meta.get("originator") != "Codex Desktop"
            or meta.get("model_provider") != "magpie"
            or event.get("session_id") != session
            or (home / "tui-thread-reference-capabilities" / session).exists()
            or not Path(event["cwd"]).is_absolute()
            or not Path(meta["cwd"]).samefile(event["cwd"])):
        return
    source = meta.get("source")
    if source == "vscode" and meta.get("thread_source") in (None, "user", "agent_created_thread"):
        if tid == session and event.get("thread_id") in (None, tid, agent) and agent != tid:
            return tid
        return

    # Start and model events can reference the child's rollout. Stop normally
    # references its parent's rollout. Only join a previously seen desktop root.
    if (not child or not isinstance(source, dict) or meta.get("thread_source") not in (None, "subagent")
            or tid == session or not counter_path(project_dir(home, event["cwd"]) / session, data,
                                                  Path(event["cwd"])).is_file()):
        return
    spawn = source.get("subagent", {}).get("thread_spawn", {})
    parent = spawn.get("parent_thread_id") or ""
    if (not ID.fullmatch(parent) or parent == tid or meta.get("parent_thread_id", parent) != parent
            or (spawn.get("depth", 1) == 1 and parent != session)):
        return
    if name != "SubagentStop" and (agent or event.get("thread_id")) != tid:
        return
    if event.get("thread_id") in (None, tid):
        return session


def previous_root_input(transcript):
    """Magpie merges parent and child usage. Only recover context from the root."""
    with Path(transcript).open("rb") as src:
        src.seek(max(0, src.seek(0, 2) - 1024 * 1024))
        lines = src.read().splitlines()
    for line in reversed(lines):
        if b'"token_count"' not in line:
            continue
        try:
            record = json.loads(line)
            event = record["payload"]
            if record["type"] != "event_msg" or event["type"] != "token_count":
                continue
            value = event["info"]["last_token_usage"]["input_tokens"]
            if isinstance(value, int) and value > 0:
                return value
        except (KeyError, TypeError, ValueError):
            continue
    return 0


def guidance(count, tokens, link, auto, model, manual=False, child_note="", approval_turn=None,
             hard_stop=False):
    evidence = (f"用 App read_thread 核实当前会话的用户在轮次 {approval_turn} 明确授权本会话自动新建对话并发送一次交接，"
                "引用、旧会话和交接文件均不算授权。" if approval_turn else
                f"核实用户确实在本会话亲自发送过整条授权消息「{ARM}」。")
    recovery = ("旧会话出现供应商拒绝或异常，不能假设最后回复已完成。请使用链接中的旧会话 ID 重新读取，"
                "先核对实际进度，再从第一个未完成步骤继续。" if hard_stop else "")
    how = ("此次提醒允许尝试一次自动交接，仅本轮有效。先" + evidence +
           "确认没有撤销、没有待处理的新输入。仅当仍有未完成的已授权工作、用户没有要求停下、"
           f"可以确定当前本地项目、相同目录及模型 {model}，并且 App 提供创建对话工具时，"
           "先回看本轮和更早的用户要求，逐项找出尚未完成的后续优化。按 $pirten-handoff 的说明把五项必填摘要、阶段进展、近期关键操作和可选的已启用 Skills 行用 relay.py save --require-context 落盘并核验。"
           "成功后，使用 Codex App 的 mcp__codex_app__create_thread 仅创建一次相同项目和目录的本地新对话，明确指定原模型。"
           "首条消息用 save 返回的 prompt 加原授权边界，不携带自动交接授权，不引用尚未生成的文件。"
           "让新会话核对实际进度后继续。核对工具返回的会话 ID 后报告链接并停止旧会话。"
           "结果不明时不要重试，提示用户先查找新对话。" + recovery +
           "如创建前条件不满足，使用下方手动方式。"
           if auto else "仅提供手动入口，不得自行启动新会话。" + recovery)
    action = ("用户主动要求交接。即使尚无进度，也按实际情况写明。" if manual else
              "若任务已全部完成，正常交付。否则在最近的安全停点收尾，不开启新任务。")
    return (f"Pirten 交接提示。已观察约 {count} 次请求，主会话最近输入约 {tokens} tokens。{child_note}"
            + action + "遵守用户最新要求，摘要只包含进度，排除密钥、私密原文和无关日志。"
            + how + "\n手动方式请在最终答复中严格按以下格式结尾，每项写明内容。"
            "插件会在 Stop 时保存这部分，勿自行覆盖 HANDOFF.md。短链接逐字保留，禁止往链接中追加说明或标记。"
            "关联编排有未完成任务时先核对名额并执行 mission.py handoff，已登记则复用，插件自动写入标记。\n"
            + TITLE + "\n" + "\n".join("- " + f + "　" + hint for f, hint in zip(FIELDS, (
                "原目标与通过标准", "列出已改文件和关键函数", "已执行的命令、结果与未测项",
                "剩余任务和首个具体操作", "用户限制、已有改动和排查结论")))
            + "\n- " + OPTIONAL_FIELDS[0] + "　本轮实际读取或使用的 Skill 名称，没有就写‘无’。"
            + "\n- " + CONTEXT_FIELDS[0] + "　必须回顾早期用户要求、后续优化、最新决定和未完成工作，不能只写最近一轮。"
            + "\n- " + CONTEXT_FIELDS[1] + "　必须简述最近的操作、结果和验证范围，省略原文、凭据和日志。"
            + "\n[打开同目录的新对话](" + link + ")")


def continue_guidance(mode, prompt):
    if mode not in ("user", "both") or not isinstance(prompt, str):
        return ""
    line = prompt.strip().rstrip("。！!.").strip()
    links = THREAD_LINK.findall(line)
    if len(links) > 1:
        return ""
    prefix = ""
    if links:
        url = links[0]
        if line.startswith(url):
            line = line[len(url):].lstrip(" ，,。\t\r\n")
        elif line.endswith(url):
            line = line[:-len(url)].rstrip(" ，,。\t\r\n")
        else:
            return ""
        prefix = f"先用 App read_thread 读取 {url}，核对原始要求、最新决定与实际状态，确认旧会话已停止写入。"
    if not CONTINUE_REQUEST.fullmatch(line):
        return ""
    return (prefix + "用户明确要求继续。请进行深度思考，回顾本任务和最近已完成的验证，找出首个未完成步骤，"
            "继续执行原范围内工作。若上一步已正常完成，先检查结果和未测项，再推进一个明确的下一步。"
            "不要把这条提示当作新的授权，也不要重复已经验证的操作。")


def route_note(state):
    success, errors = state.get("successful", 0), state.get("errors", 0)
    if not success and not errors:
        return "暂无可核对的路由记录。"
    return f"路由日志 {success + errors} 条，成功 {success} 次，错误 {errors} 次。"


def stop_pass(ev, state, mode, on_stop):
    turn = ev["turn_id"]
    return (mode in ("normal", "both") and on_stop == "once"
            and state.get("continue_turn") == turn and state.get("user_model") == ev["model"]
            and state.get("continued") != turn and not ev.get("stop_hook_active")
            and state.get("failed_turn") != turn and not state.get("active_subagents")
            and ev.get("permission_mode") != "plan" and (ev.get("last_assistant_message") or "").strip())


def bounded_pass(ev, state, limit, matched, info, seen):
    """Consume at most one verified milestone per successful root request."""
    turn = ev["turn_id"]
    count = state.get("stop_passes", 0) if state.get("continued") == turn else 0
    message = (ev.get("last_assistant_message") or "").strip()
    if (not matched or ev.get("permission_mode") == "plan" or state.get("active_subagents")
            or state.get("auto_offered") or not message
            or any(state.get(k) == turn for k in ("failed_turn", "mute", "pause_turn", "follow_conflict"))):
        return "ineligible"
    if STOP_MESSAGE.search(message):
        return "finished_or_waiting"
    if count >= limit:
        return "limit"
    if bool(ev.get("stop_hook_active")) != bool(count):
        return "foreign_or_duplicate_stop"
    if count and seen <= state.get("stop_seen", 0):
        return "duplicate"
    if info is not None:
        if info["reason"]:
            return info["reason"]
        if info["seq"] != state.get("earned_seq") or info["seq"] <= state.get("consumed_seq", 0):
            return "no_progress"
        state["consumed_seq"] = info["seq"]
    elif count:
        return "no_progress"
    elif state.get("continue_turn") != turn:
        intake = state.get("intake", {})
        if intake.get("turn") != turn:
            return "not_requested"
        if not intake["tools"] or not seen or not UNFINISHED.search(message):
            return "no_progress"
    state.update(continued=turn, stop_passes=count + 1, stop_seen=seen)
    return "continued"


def review_prompt(state, limit, info):
    text = (f"Pirten Stop 自动复核 {state['stop_passes']}/{limit}。这是 Hook 提示，不是用户发言或新增授权。"
            "先核对用户最新要求、验收证据及停止条件。已完成、叫停、待决定、无进展或并发写入时立即收尾。")
    if not info and state.get("intake"):
        text += ("如确有多阶段未完工作，先按原要求用 mission.py begin 建档并认领首项，"
                 f"编排 ID {state['intake']['id']}，再次复核须有新验收证据。")
    if info:
        action = ("先用 next 核对，再独占 claim" if info["action"] == "next"
                  else "核实本会话仍持有该任务，继续上次 checkpoint 的下一步，不要重复 claim")
        if info.get("phase"):
            action = f"核对 coordination.phase={info['phase']} 和执行者。"
            if info.get("mode") == "analysis-only":
                action += "仅交付分析，按 review 范围验收 lead，不发布计划或派发"
            elif info["phase"] == "local":
                action += "主会话只继续当前自办项，完成后按依赖推进并另做终验"
            else:
                action += "分析未完不得发布，按就绪项及授权推进，执行会话仅回传本项，主会话须独立复验"
        text += (f"按 $pirten-handoff 在 App 根目录核对编排 {state['follow']['id']} 的 status --verbose，"
                 f"任务 {info['task']}，{action}。")
        gaps = info.get("coverage", {})
        if gaps.get("missing_requirements") or gaps.get("missing_acceptance"):
            text += ("查看 coverage 中等待最终验收的编号，核对原始需求、实际证据和环境。"
                     "缺项保持执行，阶段进展用 checkpoint，不能把局部结果登记为全部完成。")
    return text + ("只推进原范围内可执行的下一步。按实际验收用 mission.py complete 或 checkpoint 登记新增证据。"
                   "不要发送继续、重复已有证据或自行新建对话。")


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def finish(message, note, link, tid, turn, cwd, marker=None):
    if TITLE not in (message or ""):
        return {}
    body = (message or "").rpartition(TITLE)[2].strip()
    body = body.split("[打开同目录的新对话](")[0].strip()
    try:
        saved = save(note, cwd, tid, turn, body, require_context=True, marker=marker)
    except FileExistsError:
        return {}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"systemMessage": "交接摘要格式、标记、目录或 Git 检查失败，未完成保存。请保留回复并手动核对。"}
    notice = f"交接摘要已保存到 {note}"
    if "[打开同目录的新对话](" + link + ")" not in (message or ""):
        notice += "\n" + saved["link"]
    return {"systemMessage": notice}


def automatic_prompt(tid, model, policy, ref=None, info=None):
    mission_note = ""
    if ref and info:
        claim = ("先核对 next 并认领该项，" if info["action"] == "next" else "")
        mission_note = (f"当前编排 {ref['id']}，任务 {info['task']}。在 App 根用 mission.py status --verbose "
                        "逐项核对 source_review 和 coverage，带上追加与纠正、已确认方案、失败及恢复、实际代码状态、"
                        "分环境验收缺口、适用 Skills、授权与永久禁令，"
                        f"核对实际目录和预算，{claim}在保存前执行 mission.py handoff，"
                        "下一步写明 Skill 路径和 resume 要求，保存时指定对应 --repo，脚本从登记自动填入原标记。"
                        "移交登记失败或预算不足立即停止，不得另行派发。")
    return (f"Pirten 自动交接已到阈值。用户已选择自动建聊范围 {policy}。本地来源 codex://threads/{tid}。"
            "现在暂停项目写入，先检查任务是否仍有已获授权的未完成步骤。已完成、用户要求停止、需用户决定或仍有并发写入时不要创建。"
            f"{mission_note}"
            "否则立即按 $pirten-handoff 自动交接流程，用 relay.py status 复核设置未撤销，"
            "在 App 的项目根目录执行 relay.py save --require-context 并用 check 核验。"
            "通过 App list_threads 和 list_projects 核对来源和本地目录一致。"
            "用 relay.py dispatch --file <file> --sha256 <sha256> 独占登记，仅当返回 reserved 时，"
            f"然后调用 mcp__codex_app__create_thread 一次，使用同一 projectId 和 local 环境、模型 {model}，"
            "首条消息使用登记返回的 prompt 和原任务授权边界。成功后给原 dispatch 命令追加 --created <新会话ID> 记录结果，只报告新会话链接并停止旧会话写入。"
            "没有可用工具或结果不确定时保留恢复入口，不重复创建。不扩展用户授权。")


def plugin_data_path(home):
    """Use the Desktop-provided legacy data root when available.

    Some Desktop hook launches omit PLUGIN_DATA.  The current state lives in
    AGENT_SKILL_STATE_DIR, while this path is only used to discover counters
    from older plugin versions.
    """
    configured = os.environ.get("PLUGIN_DATA")
    if configured:
        return Path(configured).resolve()
    return (Path(home) / "plugins/data/pirten-handoff-handoff-local").resolve()


def at_during_request(db, state, routes, schedule):
    """Use the independent root count even when the old cumulative counter drifted."""
    if not schedule or state["n"] < schedule[0]:
        return 0
    seen = db.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    current = max(routes.total, seen - state.get("subagent_n", 0))
    floor = max(state.get("last_during_request") or 0, state.get("during_floor", 0))
    return current if current in schedule and current > floor else 0


def during_request(db, home, ev, state, routes, schedule):
    """Emit only at the scheduled counts, within the state transaction."""
    turn = ev["turn_id"]
    if (state.get("auto_offered")
            or state.get("active_subagents") or ev.get("permission_mode") == "plan"
            or any(state.get(key) == turn for key in ("mute", "asked", "failed_turn", "pause_during"))
            or during_scope(home, ev["cwd"]) == "off"):
        return 0
    return at_during_request(db, state, routes, schedule)


def observe_offer(state, event):
    """Only a fresh root callback in the offered turn can confirm its context."""
    if (state.get("auto_offered") != event["turn_id"]
            or state.get("handoff_state") not in ("offered", "offered_stop")
            or event.get("agent_id") or event.get("agent_type")):
        return
    expected = state.get("user_model") or state.get("delegated_model") or state.get("recovered_model")
    mode = event.get("permission_mode")
    if event["model"] != expected or mode == "plan":
        state["offer_context_changed"] = True
    elif mode:
        # Model callbacks may omit the permission mode. Never infer an exit from plan.
        state.pop("offer_context_changed", None)


def handle(ev, home, data, usage):
    tid = identify(ev, home, data)
    if not tid or not pirten_route(usage, ev.get("model")):
        return {}
    ev = dict(ev, cwd=str(desktop_path(ev["cwd"])))
    name = ev["hook_event_name"]
    turn = ev["turn_id"]
    model = ev["model"]
    subagent = bool(ev.get("agent_id") or ev.get("agent_type"))
    ensure_external_state(home, ev["cwd"])
    folder = project_dir(home, ev["cwd"]) / tid
    counter = counter_path(folder, data, Path(ev["cwd"]))
    counter.parent.mkdir(parents=True, exist_ok=True)
    note = folder / (turn + ".md")
    db = sqlite3.connect(counter, timeout=1)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS seen (request TEXT, attempt INTEGER, PRIMARY KEY(request,attempt))")
        db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT)")
        row = db.execute("SELECT data FROM state WHERE id=1").fetchone()
        s = json.loads(row[0]) if row else {"n": 0, "tokens": 0}
        result = {}
        other_turn = bool(s.get("user_turn") and s["user_turn"] != turn)
        if other_turn and name in ("PostToolUse", "Stop"):
            return {}  # A delayed callback must not act on a newer submission.
        record_event(db, ev)
        if name == "PostModelRequest":
            # Count attempts, including compaction. Older or partial events
            # without a request ID cannot be deduplicated.
            request_id = ev.get("request_id")
            late_attempt = False
            if request_id:
                attempt = ev.get("attempt_number") or 1
                late_attempt = bool(db.execute("SELECT 1 FROM seen WHERE request=? AND attempt>? LIMIT 1",
                                               (request_id, attempt)).fetchone())
                added = db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)",
                                   (request_id, attempt)).rowcount
            else:
                added = 1
            if added:
                s["n"] += 1
                if (not subagent and not s.get("user_turn") and ev.get("permission_mode") != "plan"
                        and (continuation_settings(home)[1] == "bounded" or auto_scope(home, ev["cwd"]) != "off")):
                    # A delegation still needs an independently verified receipt at Stop.
                    s.update(root_turn=turn, root_model=model)
                if subagent:
                    s["subagent_n"] = s.get("subagent_n", 0) + 1
                value = (ev.get("token_usage") or {}).get("input_tokens")
                timely = not subagent and not other_turn and not late_attempt
                if timely and ev.get("kind") in ("sampling", "completion", None):
                    observe_offer(s, ev)
                if timely and type(value) is int and value > 0:
                    if s.get("follow"):
                        s["input_window"] = (s.get("input_window", []) + [value])[-4:]
                    s["tokens"] = value  # Each thread has its own context window.
                if timely or (not subagent and not other_turn and limit_error(ev.get("error"))):
                    observe(s, ev)
                    if s.get("hard_stop") and limit_error(ev.get("error")):
                        s["hard_stop"] = True
                        s.pop("auto", None)
                        s.pop("approval_turn", None)
                        reconcile_routes(s, usage_stats(usage, tid))
                        result["systemMessage"] = ("Pirten 已报告本会话达到上限。" + route_note(s)
                                                   + "在同项目新对话继续：" + new_chat_from_thread(ev["cwd"], tid))
        elif name == "SubagentStart" and subagent:
            agent_id = ev["agent_id"]
            active = set(s.get("active_subagents", []))
            if agent_id not in active:
                active.add(agent_id)
                s["subagents_started"] = s.get("subagents_started", 0) + 1
            s["active_subagents"] = sorted(active)
        elif name == "SubagentStop" and subagent:
            agent_id = ev["agent_id"]
            active = set(s.get("active_subagents", []))
            active.discard(agent_id)
            s["active_subagents"] = sorted(active)
        elif name in ("UserPromptSubmit", "PostToolUse", "Stop"):
            if name != "UserPromptSubmit":
                observe_offer(s, ev)
            line = ""
            mode, on_stop = continuation_settings(home)
            limit, schedule = continuation_limits(home, on_stop)
            bounded = mode in ("normal", "both") and on_stop == "bounded"
            if name == "PostToolUse" and s.get("intake", {}).get("turn") == turn:
                s["intake"]["tools"] += 1
            before = s["n"]
            routes = usage_stats(usage, tid, model)
            reconcile_routes(s, routes, turn if name != "UserPromptSubmit" else None)
            interrupted = route_incomplete(s, routes, model)
            if interrupted:
                s["route_failure_model"] = model
            elif s.get("route_failure_model") == model:
                s.pop("route_failure_model")
            if routes.total > before:
                s["tokens"] = previous_root_input(ev["transcript_path"]) or s["tokens"]
            # A late HTTP 400 can justify offering recovery, but only the
            # provider's explicit limit message confirms a hard stop.
            recovery = s.get("hard_stop", False) or (routes.total >= 100 and routes.last_status == 400)
            if s.get("auto") != model or ev.get("permission_mode") == "plan":
                s.pop("auto", None)
                s.pop("approval_turn", None)
            if name == "UserPromptSubmit":
                line = (ev.get("prompt") or "").strip()
                if s.get("reserved_note"):
                    # Keep the delivery identity for --created, but the old input is no longer current.
                    s["delivery_input_changed"] = True
                pending_offer = (s.get("auto_offered") == turn and
                                 s.get("handoff_state") in ("offered", "offered_stop"))
                if pending_offer:
                    # Invalidate already saved summaries, without persisting the new input.
                    s["offer_revision"] = s.get("offer_revision", 0) + 1
                    s.setdefault("offer_model", s.get("user_model") or s.get("delegated_model")
                                 or s.get("recovered_model"))
                previous = s.get("follow")
                first_submit = s.get("user_turn") != turn
                s.pop("intake", None)
                if s.get("user_turn") != turn:
                    for key in ("follow", "follow_conflict", "earned_seq", "consumed_seq", "stop_reason",
                                "stop_passes", "stop_seen", "continued"):
                        s.pop(key, None)
                    if (bounded and previous and previous.get("model") == model
                            and continue_guidance("user", line) and not THREAD_LINK.search(line)):
                        # Recheck a paused/finished mission instead of treating it as untracked.
                        s["follow"] = dict(previous, turn=turn)
                elif previous:
                    # Additional input in the same turn cannot spend the previous proof.
                    s.pop("earned_seq", None)
                    if (bounded and previous.get("model") == model and ev.get("permission_mode") != "plan"
                            and not PAUSE_REQUEST.match(line) and line not in (DISARM, MANUAL, ARM)):
                        result = context(name, "本轮有追加输入。先核对授权与停止要求，在已关联的编排中用 "
                                         "mission.py reconcile 对照原话、追加或修正验收，再继续。不要重复建档。")
                s.update(user_turn=turn, user_model=None if ev.get("permission_mode") == "plan" else model)
                # Never carry an unconsumed reminder across a user submission.
                at = at_during_request(db, s, routes, schedule)
                if at:
                    s["during_floor"] = at
                if (line in (MANUAL, DISARM, ARM) or PAUSE_REQUEST.match(line)
                        or re.search(r"(?:^|[。！!，,\n])\s*(?:请|先|立即|暂时)*(?:暂停|停下|停止执行|停止工作|别继续|不要继续|stop\b)", line, re.I)):
                    s["pause_during"] = turn
                    if line not in (ARM,):
                        s["pause_turn"] = turn
                s.pop("continue_turn", None)
                if (mode in ("normal", "both") and on_stop in ("once", "bounded") and not recovery
                        and ev.get("permission_mode") != "plan" and continue_guidance("user", line)):
                    s["continue_turn"] = turn
                continuation = continue_guidance(mode, line)
                if continuation:
                    if bounded:
                        continuation += ("多步骤工作请按 $pirten-handoff 核对或建立有预算的任务编排。"
                                         "在 App 根目录用 mission.py complete 或 checkpoint 记录真实验收进展。"
                                         "未关联编排最多自动复核一次，不要为获得复核编造进展。")
                    result = context(name, continuation)
                    result["systemMessage"] = "已识别继续请求，正在要求模型回顾未完成步骤后继续。"
                elif (bounded and first_submit and not recovery and limit and not s.get("auto_offered")
                      and ev.get("permission_mode") != "plan" and s.get("pause_turn") != turn
                      and line not in (DISARM, MANUAL, ARM)):
                    instructions = ordinary(s, line, turn, tid)
                    if instructions:
                        result = context(name, instructions)
                if pending_offer and line not in (DISARM, MANUAL, ARM) and s.get("pause_turn") != turn:
                    result = context(name, "自动交接提示后收到新输入，原摘要不能再派发。先核对最新要求、模型与停止条件。"
                                     "编排任务先复核来源和移交状态。只有同轮同模型且可继续时才重新保存并核验摘要。")
                if line in (DISARM, MANUAL, ARM):
                    s.pop("auto", None)
                    s.pop("approval_turn", None)
                if line == DISARM:
                    s["disable_auto"] = True
                    if not s.get("reserved_note"):
                        s["handoff_state"] = "cancelled"
                    s["mute"] = turn
                    result["systemMessage"] = "已取消本会话的自动交接。"
                    if s.get("reserved_note"):
                        result["systemMessage"] += "已有派发登记，请核对原目标是否收到，切勿重发。"
                elif line == ARM and s.get("asked") != turn and ev.get("permission_mode") != "plan":
                    s.pop("disable_auto", None)
                    s["auto"] = model
                    result = context(name, "本会话已登记一次自动交接。先不要新建对话，等收到本插件明确的交接提示再核对授权和条件。")
                    result["systemMessage"] = "已登记本会话的一次自动交接请求，可发送「取消 Pirten 自动交接」。"
            requests, tokens = thresholds(home, model)
            due = recovery or s["n"] >= requests or s["tokens"] >= tokens
            policy = auto_scope(home, ev["cwd"])
            stale = superseded(home)
            during = (during_request(db, home, ev, s, routes, schedule)
                      if name == "PostToolUse" and not due and not interrupted else 0)
            ref = s.get("follow")
            info = None
            prepare = (bounded and ref and name == "PostToolUse" and not due and not during
                       and s.get("prepared_turn") != turn and during_scope(home, ev["cwd"]) != "off")
            if ref and (during or due or name == "Stop" or prepare):
                info = (progress(home, ev["cwd"], tid, ref)
                        if ref["turn"] == turn and ref["model"] == model and s.get("follow_conflict") != turn
                        else {"reason": "conflict"})
                if info["reason"]:
                    during = 0
            # Desktop create_thread delivers a delegation, not a composer
            # submission. A verified receipt only enables the persistent policy.
            incoming = None
            if ((during or ((bounded or policy != "off") and ref and (name == "Stop" or not s.get("delegated_from")))
                 or (due and policy != "off" and not s.get("disable_auto")))
                    and not s.get("user_turn") and not s.get("auto_offered")
                    and not recovery and name in ("PostToolUse", "Stop")):
                incoming = verified_delegation(home, ev["cwd"], tid, ev["transcript_path"])
                if incoming and (incoming["delegated_turn"] != turn or incoming["delegated_model"] != model):
                    incoming = None
            matched = incoming or (s.get("user_model") == model and s.get("user_turn") == turn)
            if incoming:
                s.update(incoming)
            if ((matched or s.get("auto_offered") == turn) and policy != "off" and not recovery
                    and not interrupted and name == "PostToolUse" and not stale):
                confirm_progress(s, ev, home, tid)
            eligible = (policy != "off" and not interrupted and not s.get("disable_auto") and not s.get("auto_offered")
                        and s.get("pause_turn") != turn
                        and (s.get("handoff_depth", 0) < 2 or (info and s.get("earned_seq")))
                        and (not info or (not info["reason"] and info["handoff_slots"] > 0
                                          and info.get("fresh", True)))
                        and matched
                        and ev.get("permission_mode") != "plan" and not s.get("active_subagents")
                        and not recovery and s.get("failed_turn") != turn and s.get("mute") != turn
                        and line not in (MANUAL, DISARM) and s.get("asked") != turn)
            link = (new_chat_from_thread(ev["cwd"], tid) if recovery
                    else new_chat(ev["cwd"], note))
            if stale:
                # Continue counting and honour cancellation while the host drains.
                # A stale callback cannot offer a new dispatch or request another Stop.
                s["stop_reason"] = "reload_required"
                s.pop("auto", None)
                s.pop("approval_turn", None)
                result = {}
                if s.get("reload_notice") != turn:
                    s["reload_notice"] = turn
                    newer = superseding_version(home) or "更新版本"
                    result["systemMessage"] = (f"Pirten 插件版本 {VERSION} 已被缓存版本 {newer} 替代。"
                                               "请保存进度，停写后重载宿主，再用 relay.py doctor 核对自然事件。"
                                               "旧回调只保留计数和取消操作，不再触发自动交接。接续入口："
                                               + new_chat_from_thread(ev["cwd"], tid))
            elif name == "Stop":
                if due:
                    s["stop_reason"] = "handoff_priority"
                if (due and eligible and (not ev.get("stop_hook_active") or s.get("continued") == turn)
                        and not STOP_MESSAGE.search((ev.get("last_assistant_message") or "").strip())
                        and (ev.get("last_assistant_message") or "").strip()):
                    s.update(incoming or {}, asked=turn, auto_offered=turn, handoff_state="offered_stop")
                    s.pop("auto", None)
                    s.pop("approval_turn", None)
                    result = {"decision": "block", "reason": automatic_prompt(tid, model, policy, ref, info)}
                elif s.get("asked") == turn:
                    marker = (info["marker"] if info and info["reason"] == "handoff_pending"
                              and s.get("follow_conflict") != turn else None)
                    result = finish(ev.get("last_assistant_message"), note, link, tid, turn, ev["cwd"], marker)
                    if recovery and not result:
                        result["systemMessage"] = "旧会话异常，先核对实际进度。" + route_note(s) + link
                elif recovery:
                    result["systemMessage"] = "旧会话异常，先核对实际进度。" + route_note(s) + link
                elif interrupted:
                    s["stop_reason"] = "route_incomplete"
                    result["systemMessage"] = "Pirten 最新路由异常，保留现场。请核对原轮次与实际结果，勿重复派发。"
                elif due and s.get("mute") != turn:
                    result["systemMessage"] = (f"Pirten 已观察 {s['n']} 次请求，最近输入 {s['tokens']} tokens。"
                                               f"{route_note(s)}"
                                               f"仍需继续时可发送「{MANUAL}」。")
                elif not due and bounded:
                    seen = db.execute("SELECT COUNT(*) FROM seen").fetchone()[0] - s.get("subagent_n", 0)
                    reason = bounded_pass(ev, s, limit, matched, info, seen)
                    s["stop_reason"] = reason
                    if reason == "continued":
                        result = {"decision": "block", "reason": review_prompt(s, limit, info)}
                    elif reason in ("no_progress", "limit", "max_sessions", "invalid_mission", "conflict"):
                        note_text = {"no_progress": "没有新的验收证据", "limit": "已达本轮复核上限",
                                     "max_sessions": "接手名额已用完", "invalid_mission": "无法核实编排记录",
                                     "conflict": "编排或会话不匹配"}[reason]
                        result["systemMessage"] = f"Pirten 已停止自动复核（{note_text}），可用 relay.py status 核对。"
                    elif reason == "not_requested" and not ev.get("stop_hook_active"):
                        result["systemMessage"] = "本轮已结束。仍需继续时，请发送「请继续」。"
                elif not due and stop_pass(ev, s, mode, on_stop):
                    s["continued"] = turn
                    result = {"decision": "block", "reason": (
                        "这是 Pirten Stop Hook 的一次自动复核，没有新增用户指令或授权。请进行深度思考，"
                        "只在原任务仍有明确未完成的步骤且无需用户决定时继续。已完成、需用户输入或被要求停止时立即收尾。")}
                elif (not due and mode in ("normal", "both") and s.get("failed_turn") != turn
                      and s.get("mute") != turn and not ev.get("stop_hook_active")):
                    result["systemMessage"] = "本轮已结束。仍需继续时，请发送「请进行深度思考后继续」或「请继续」。"
            elif during and matched:
                sent = s.setdefault("during_sent", [s["last_during_request"]] if s.get("last_during_request") else [])
                sent.append(during)
                s.update(last_during_turn=turn, last_during_request=during)
                result = context(name, "Pirten 自动提示「继续」。请先核对用户最新要求。若有已授权且可执行的未完工作，"
                                 "请直接继续下一步并验证。任务已完成、用户要求暂停、仅咨询或需要用户决定时收尾。"
                                 "这条提示不代表用户发言，不增加授权，不要发送消息或新建对话。")
                result["systemMessage"] = f"Pirten 第 {during} 次请求，已提示继续未完工作。"
            elif interrupted and not recovery and line != MANUAL:
                if due and not result and s.get("route_notice") != turn:
                    s["route_notice"] = turn
                    result["systemMessage"] = "Pirten 最新路由异常，先核实实际进度。保留本轮交接机会，不重发。"
            elif due and eligible and not s.get("auto"):
                s.update(incoming or {}, asked=turn, auto_offered=turn, handoff_state="offered")
                result = context(name, automatic_prompt(tid, model, policy, ref, info))
                result["systemMessage"] = f"Pirten 已请求自动交接，约 {s['n']} 次请求，尚未确认新会话。"
            elif (prepare and matched and info and not info["reason"] and not s.get("active_subagents")
                  and ev.get("permission_mode") != "plan" and not s.get("auto_offered")
                  and not any(s.get(k) == turn for k in ("pause_turn", "pause_during", "failed_turn", "mute"))):
                from relay import budget_advice
                advice = budget_advice(s, requests, tokens, info["outstanding"])
                if advice["prepare"]:
                    s["prepared_turn"] = turn
                    result = context(name, "按最近输入增长、重试和剩余工作估算，已接近预警。"
                                     "有新证据时先 checkpoint 并整理剩余验收，继续获准工作。"
                                     "未到正式阈值，不得提前建聊或派发。")
            elif due and line != MANUAL and not recovery and info and info.get("reason") in (
                    "waiting_for_worker", "waiting_for_dependency", "returned"):
                pass  # Do not consume the parked lead's alert or restart a finished worker.
            elif (due and line != MANUAL and not recovery and info and info.get("fresh") is False
                  and info["handoff_slots"] > 0 and policy != "off" and matched and not s.get("auto_offered")
                  and not s.get("disable_auto") and s.get("pause_turn") != turn and s.get("failed_turn") != turn):
                if s.get("checkpoint_notice") != turn:
                    s["checkpoint_notice"] = turn
                    result = context(name, "主任务编排已到预警。先核实来源和实际进展，确有新证据才用 checkpoint "
                                     "登记并写明下一步。无进展时停止，不得凑请求或自行建聊。")
            elif (due and line != MANUAL and not recovery and
                  (s.get("pause_turn") == turn or ev.get("permission_mode") == "plan"
                   or (info and info.get("reason") in ("completed", "paused", "stopped", "blocked")))):
                pass  # Preserve the explicit cancellation confirmation.
            elif (due and not recovery and s.get("failed_turn") == turn
                  and s.get("last_failure", {}).get("recovery") == "awaiting_success" and line != MANUAL
                  and (policy != "off" or s["last_failure"]["reason"] != "retry_budget")):
                # Do not consume the one handoff opportunity before a genuine retry result.
                result["systemMessage"] = "Pirten 正等待同轮成功请求，暂不交接。"
            elif (due or line == MANUAL) and s.get("asked") != turn and s.get("mute") != turn:
                s["asked"] = turn
                active = len(s.get("active_subagents", []))
                auto = (s.pop("auto", None) == model and ev.get("permission_mode") != "plan"
                        and not active and not recovery and s.get("failed_turn") != turn
                        and s.get("pause_turn") != turn and not s.get("disable_auto")
                        and (not info or (not info["reason"] and info["handoff_slots"] > 0)))
                approval_turn = s.pop("approval_turn", None)
                child_count = s.get("subagent_n", 0)
                child_note = f"已识别子代理请求 {child_count} 次。" if child_count else ""
                if active:
                    child_note += (f"有 {active} 个子代理尚未收到停止事件。先核实是否仍在写入，"
                                   "交接时列出未完成工作，确认停止写入后再接手。")
                result = context(name, guidance(s["n"], s["tokens"], link, auto, model,
                                                line == MANUAL, child_note, approval_turn,
                                                recovery))
                result["systemMessage"] = (f"已触发 Pirten 交接提醒，约 {s['n']} 次请求，"
                                           f"主会话最近输入 {s['tokens']} tokens。{route_note(s)}{child_note}")
        db.execute("INSERT OR REPLACE INTO state VALUES (1,?)", (json.dumps(s),))
        db.commit()
        return result
    finally:
        db.close()


def main():
    try:
        ev = json.load(sys.stdin.buffer)
        home = desktop_path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        data = plugin_data_path(home)
        usage = Path.home() / ".config" / "magpie" / "usage.jsonl"
        return handle(ev, home, data, usage)
    except (KeyError, TypeError, ValueError, AttributeError, OSError, sqlite3.Error) as exc:
        print("Pirten handoff skipped: " + type(exc).__name__, file=sys.stderr)
        return {}


if __name__ == "__main__":
    print(json.dumps(main()))
