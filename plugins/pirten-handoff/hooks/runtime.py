"""Bounded outcome tracking. No prompt bodies, provider errors or tool output are stored."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from relay import CANCELLED, FAILED, error_text, limit_error, outcome, verified_delegation

VERSION = json.loads((Path(__file__).resolve().parents[1] / ".codex-plugin/plugin.json").read_bytes())["version"]
MAX_TRANSIENT = 3
TRANSIENT = re.compile(
    r"\b(?:408|502|503|504|eof|timeout|timed out|temporarily unavailable|connection reset|"
    r"stream disconnected|connection closed|connection aborted|broken pipe|network error|"
    r"forcibly closed|reset by peer|connection timed out|deadline exceeded)\b|超时|连接重置|服务临时不可用", re.I)
PERMANENT = re.compile(
    r"\b(?:401|403|certificate|x509|unauthorized|forbidden|permission denied|invalid_api_key|"
    r"authentication|invalid request|context_length_exceeded)\b|证书|权限不足|鉴权失败", re.I)
CANCEL = re.compile(r"\b(?:user (?:has )?cancel[le]+d|cancel[le]+d by (?:the )?user|user abort(?:ed)?)\b|用户(?:主动)?取消", re.I)
ACTION = re.compile(r"修复|修改|开发|实现|部署|安装|编写|整理|排查|执行|制作|构建|验证|验收|整合|升级|迁移|测试|"
                    r"优化|\b(?:build|implement|fix|install|update|refactor|migrate|test|develop|optimize)\b", re.I)
DISCUSS = re.compile(r"^[^\n]{0,32}(?:如何|为什么|能否|是否|怎么|请问|可否)|[？?]\s*$|"
                     r"仅(?:讨论|分析|评估|解释)|先(?:评估|分析一下)|只(?:分析|讨论|解释|读|评估)|不要(?:动|改|修改|执行)|"
                     r"暂不|不修改|无需操作|(?:^|\s)(?:explain|why|how|read.only|do not|don't)\b", re.I)
UNFINISHED = re.compile(r"仍(?:有|待|需)|尚(?:有|需|待|未)|未完成|还需|接下来|下一步|待(?:验证|测试|执行)|"
                        r"\b(?:pending|remaining|next step|still need)\b", re.I)


def superseding_version(home):
    """Return the newest cached version when it is newer than this callback."""
    cache = home / "plugins/cache/handoff-local/pirten-handoff"
    if Path(__file__).resolve().parents[1] != cache / VERSION:
        return None
    current = tuple(map(int, VERSION.split(".")))
    try:
        versions = [child.name for child in cache.iterdir()
                    if re.fullmatch(r"\d+\.\d+\.\d+", child.name)
                    and (child / ".codex-plugin/plugin.json").is_file()
                    and tuple(map(int, child.name.split("."))) > current]
    except OSError:
        return None
    return max(versions, key=lambda value: tuple(map(int, value.split("."))), default=None)


def superseded(home):
    """An older process can still receive callbacks after a newer cache is staged."""
    return superseding_version(home) is not None


def record_event(db, event):
    """Each version writes its own heartbeat; legacy databases stay readable."""
    db.execute("CREATE TABLE IF NOT EXISTS hook_runs (event TEXT PRIMARY KEY, version TEXT, "
               "turn TEXT, runs INTEGER, last_utc TEXT, model TEXT, mode TEXT)")
    db.execute("INSERT INTO hook_runs VALUES(?,?,?,1,?,?,?) ON CONFLICT(event) DO UPDATE SET "
               "version=excluded.version,turn=excluded.turn,runs=runs+1,last_utc=excluded.last_utc,"
               "model=excluded.model,mode=excluded.mode",
               (event["hook_event_name"], VERSION, event["turn_id"], datetime.now(timezone.utc).isoformat(),
                event["model"], event.get("permission_mode")))


def observe(state, event):
    """Only a new, successful root sampling request may close a transient gap."""
    turn, model = event["turn_id"], event["model"]
    status = outcome(event.get("status"))
    error = error_text(event.get("error"))
    fail = state.get("last_failure", {})
    current = fail.get("turn") == turn
    if state.get("user_turn") and state["user_turn"] != turn:
        return
    if status in FAILED or event.get("error"):
        if limit_error(error):
            reason = "quota"
        elif status in CANCELLED or CANCEL.search(error):
            reason = "cancelled"
        elif PERMANENT.search(error):
            reason = "permanent"
        elif TRANSIENT.search(error) or status in ("timeout", "disconnected"):
            reason = "transient"
        else:
            reason = "unknown"
        count = (fail.get("transients", 0) if current else 0) + int(reason == "transient")
        if current and fail["recovery"] == "blocked" and reason not in ("quota", "cancelled"):
            return
        if state.get("failed_turn") == turn and not current and reason == "transient":
            reason = "legacy_unknown"
        if reason == "transient" and count > MAX_TRANSIENT:
            reason = "retry_budget"
        state["failed_turn"] = turn
        recoverable = reason in ("transient", "retry_budget")
        state["last_failure"] = dict(turn=turn, model=model, reason=reason, transients=count,
                                     recovery="awaiting_success" if recoverable else "blocked",
                                     at_request=state["n"], attempt=event.get("attempt_number") or 1,
                                     request_hash=hashlib.sha256(str(event.get("request_id")).encode()).hexdigest())
        if reason == "quota":
            state["hard_stop"] = True
        return
    if (not current or fail["recovery"] != "awaiting_success" or fail["model"] != model
            or state.get("failed_turn") != turn or state.get("hard_stop")
            or any(state.get(k) == turn for k in ("pause_turn", "mute"))
            or event.get("permission_mode") == "plan" or not event.get("request_id")
            or event.get("kind") not in ("sampling", "completion", None)
            or status not in ("success", "succeeded", "completed", "ok") or error):
        return
    same = hashlib.sha256(str(event["request_id"]).encode()).hexdigest() == fail["request_hash"]
    if same and (event.get("attempt_number") or 1) <= fail["attempt"]:
        return
    if fail["reason"] == "retry_budget":
        # Keep the per-turn budget. Excess failures require a second, independent
        # sign of progress; a success alone cannot restart Stop or dispatch.
        fail.update(recovery="awaiting_tool", success_at=state["n"])
        return
    fail.update(recovery="recovered", recovered_at=state["n"],
                evidence="higher_attempt" if same else "new_successful_request")
    state.pop("failed_turn", None)


def confirm_progress(state, event, home, tid):
    """Only a later root tool event may corroborate the post-budget recovery."""
    fail = state.get("last_failure", {})
    turn = event["turn_id"]
    if (fail.get("reason") != "retry_budget" or fail.get("recovery") != "awaiting_tool"
            or fail.get("turn") != turn or state.get("failed_turn") != turn
            or fail.get("model") != event["model"] or event["hook_event_name"] != "PostToolUse"
            or event.get("agent_id") or event.get("permission_mode") == "plan"
            or state.get("hard_stop") or state.get("disable_auto") or state.get("active_subagents")
            or any(state.get(k) == turn for k in ("pause_turn", "mute", "follow_conflict"))):
        return
    if state.get("auto_offered") or state.get("asked") == turn:
        # A failure can arrive between the offer and dispatch. Recover only the
        # existing offer, never a manual alert or an uncertain delivery.
        if (state.get("auto_offered") != turn or state.get("asked") != turn
                or state.get("handoff_state") not in ("offered", "offered_stop")
                or state.get("reserved_note") or state.get("target_thread")
                or state.get("stop_reason") == "reload_required"):
            return
        owner = next((key for key in ("user", "delegated", "recovered") if state.get(key + "_turn")), None)
        if not owner or state[owner + "_turn"] != turn or state.get(owner + "_model") != event["model"]:
            return
        if owner == "delegated":
            receipt = verified_delegation(home, event["cwd"], tid, event["transcript_path"])
            if not receipt or any(receipt[k] != state.get(k) for k in
                                  ("delegated_from", "delegated_turn", "delegated_model")):
                return
    fail.update(recovery="recovered", recovered_at=state["n"], evidence="success_then_tool")
    state.pop("failed_turn")


def ordinary(state, line, turn, tid):
    """Keep the exact source reference and fingerprint, never a copy of private input."""
    # A trailing question does not cancel an independent, explicit work request.
    request = re.split(r"[。！!\n]", line, maxsplit=1)[0]
    mixed = (request != line and request.startswith(("请", "帮我")) and ACTION.search(request)
             and not DISCUSS.search(request) and not DISCUSS.search(line.rstrip("？? \n")))
    if not ACTION.search(line) or (DISCUSS.search(line) and not mixed):
        return ""
    fingerprint = hashlib.sha256(line.encode()).hexdigest()
    mid = "work-" + turn
    state["intake"] = dict(id=mid, turn=turn, source=tid, sha256=fingerprint,
                           stages=["work", "verify"], tools=0)
    return (f"已记录本轮原始需求来源和指纹。先核对用户范围和停止条件。多阶段任务按 $pirten-handoff "
            "优先接续已关联编排。需要主任务编排时用 analyze，按授权选 --mode。仅交付分析用 analysis-only，"
            "主会话自办用 local，逐项分配用 mixed，全部独立执行用 delegated。没有建聊授权不得派发。"
            "其他多阶段任务没有编排时，在 App 根从 Skill 的 scripts 运行 mission.py begin "
            f"--project <目标目录> --id {mid} --session $env:CODEX_THREAD_ID --objective <验收目标> "
            "--requirements-file <项目外UTF-8文件>，每项独立需求单独一行，正式实测前加 [production]。"
            "链接接续先 read_thread。有中断时核实 --include-interrupted。按需用 --tasks 指定依赖。"
            "正式实测独立验收，新增步骤用 reconcile 的 new_tasks 并复核剩余名额。"
            "begin 已认领首项。先用 reconcile 逐行核对原始输入和追加要求，再用 checkpoint 或 complete 记录真实证据。"
            "单步任务直接验收。仅咨询、被叫停、待决定或未获授权不得执行。此提示不增加授权。")
