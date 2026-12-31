"""Inspect Magpie and Hook evidence. Only --record writes a local diagnostic history."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff"
sys.path[:0] = [str(PLUGIN / "skills/pirten-handoff/scripts"), str(PLUGIN / "hooks")]
import relay
from runtime import CANCEL, PERMANENT, TRANSIENT


def http_code(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def failure_reason(code, upstream, error, stop=None):
    text = relay.error_text(error)
    terminal = relay.outcome(stop)
    codes = {code, upstream}
    if relay.limit_error(text):
        return "quota"
    if CANCEL.search(text) or terminal in relay.CANCELLED:
        return "cancelled"
    if re.search(r"\b(?:certificate|x509)\b|证书", text, re.I):
        return "permanent_certificate"
    if codes & {401, 403} or PERMANENT.search(text):
        return "permanent"
    if 499 in codes:
        return "client_closed"
    if codes & {408, 502, 503, 504} or TRANSIENT.search(text) or terminal in ("timeout", "disconnected"):
        return "transient_eof" if re.search(r"\beof\b", text, re.I) else "transient"
    if terminal in relay.FAILED:
        return "stream_incomplete"
    return "unknown"


def route_health(path, tid, status):
    """HTTP success never clears a Hook failure or proves a same-turn retry."""
    total = errors = stream_errors = trailing = longest = 0
    counts = Counter()
    failure = failed_stream = None
    evidence = {}
    try:
        for total, row in enumerate(relay.session_rows(path, tid, evidence=evidence), 1):
            code = http_code(row.get("status"))
            upstream = http_code(row.get("upstream_status"))
            stream = (row.get("provider"), row.get("model"), row.get("kind"), row.get("request_type"),
                      row.get("native_session") or row.get("session"))
            if relay.clean_route(row):
                trailing = 0
                if (failure and failure["later_success_at"] is None and stream == failed_stream
                        and stream[1] and stream[-1] == tid):
                    failure["later_success_at"] = total
                continue
            errors += 1
            stream_errors += int(code == 200 and row.get("upstream_status", 200) == 200)
            trailing += 1
            longest = max(longest, trailing)
            failed_stream = stream
            failure = dict(at=total, status=code, upstream_status=upstream,
                           reason=failure_reason(code, upstream, row.get("err"), row.get("stop")), later_success_at=None)
            counts[failure["reason"]] += 1
            try:
                failure["time"] = datetime.fromisoformat(row.get("t")).isoformat()
            except (ValueError, TypeError):
                pass
    except OSError:
        return dict(scope="unavailable", last_failure=None)
    matches = (not evidence["invalid_rows"] and total == status.get("route_requests")
               and errors == status.get("errors"))
    scope = ("matching_counts" if matches else "partial_or_changed") if total else "no_rows"
    seen = status.get("identified_hook_requests")
    return dict(scope=scope, rows=total, errors=errors, by_reason=dict(counts), last_failure=failure,
                stream_errors=stream_errors, longest_error_run=longest, trailing_errors=trailing,
                routes_minus_identified=total - seen if matches and total and seen is not None else None,
                **evidence)


REASONS = ("quota", "cancelled", "permanent_certificate", "permanent", "client_closed",
           "transient_eof", "transient", "stream_incomplete", "unknown")
SCOPES = ("matching_counts", "partial_or_changed", "no_rows", "unavailable")
HANDOFFS = ("idle", "offered", "offered_stop", "reserved", "created", "cancelled")
RECOVERIES = ("awaiting_success", "awaiting_tool", "blocked", "recovered")
COUNTS = ("rows", "errors", "identified", "hook_failures", "trailing_errors")
MAX_HISTORY = 100
MAX_BYTES = 128 * 1024
COMPARISONS = {
    "route_ahead": "路由计数领先", "hook_ahead": "Hook 计数领先",
    "insufficient": "证据不足", "discontinuous": "计数回退，暂不比较",
    "caught_up": "计数已追平", "aligned": "计数一致", "unchanged": "计数未变",
    "widening": "路由领先扩大", "narrowing": "路由领先缩小", "still_ahead": "路由仍领先相同数量",
    "hook_widening": "Hook 领先扩大", "hook_narrowing": "Hook 领先缩小",
    "hook_still_ahead": "Hook 仍领先相同数量",
}


def number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def observation(status):
    """Project only telemetry, never paths, prompts, model names or error text."""
    route = status.get("route_health") or {}
    scope = route.get("scope")
    if scope not in SCOPES:
        scope = "unavailable"
    failure = status.get("last_failure")
    recovery = failure.get("recovery") if isinstance(failure, dict) else None
    if status.get("failure_scope") == "historical":
        recovery = None
    handoff = status.get("handoff_state")
    reasons = route.get("by_reason") or {}
    return dict(scope=scope, rows=number(route.get("rows")), errors=number(route.get("errors")),
                trailing_errors=number(route.get("trailing_errors")),
                handoff_state=handoff if handoff in HANDOFFS else None,
                recovery=recovery if recovery in RECOVERIES else None,
                identified=number(status.get("identified_hook_requests")),
                hook_failures=number(status.get("logged_hook_failures")),
                by_reason={key: reasons[key] for key in REASONS if number(reasons.get(key))})


def comparable(sample):
    return (sample and sample["scope"] == "matching_counts" and sample["rows"]
            and sample["identified"] is not None and sample["errors"] is not None
            and sample["errors"] <= sample["rows"])


def compare_counts(current, previous):
    """A difference is not evidence that a callback failed; compare distinct observations."""
    if not comparable(current):
        return "insufficient"
    gap = current["rows"] - current["identified"]
    if comparable(previous):
        if any(current[k] < previous[k] for k in ("rows", "identified", "errors")):
            return "discontinuous"
        prior = previous["rows"] - previous["identified"]
        if not gap and prior:
            return "caught_up"
        if gap * prior > 0:
            prefix = "hook_" if gap < 0 else ""
            if gap != prior:
                return prefix + ("widening" if abs(gap) > abs(prior) else "narrowing")
            return "unchanged" if current["rows"] == previous["rows"] else prefix + "still_ahead"
    return "route_ahead" if gap > 0 else "hook_ahead" if gap < 0 else "aligned"


def journal_path(tid):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    cwd = Path.cwd().resolve()
    relay.ensure_external_state(home, cwd)
    folder = relay.project_dir(home, cwd) / tid
    if (not relay.ID.fullmatch(tid) or folder.resolve() != folder or folder.is_symlink()
            or folder.is_relative_to(PLUGIN.parents[1])):
        raise ValueError("记录目录必须在项目外且不能重定向")
    return folder / "diagnostic-history.json"


def check_file(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError("不能重定向问题记录")
    try:
        info = path.stat()
        if not path.is_file():
            # A competing recorder may have just released its lock.
            path.stat()
            raise ValueError("问题记录必须是普通文件")
    except FileNotFoundError:
        return False
    if info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError("记录文件无效或过大，保留原文件")
    return True


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("记录包含重复字段")
    return fields


def read_history(path):
    if not check_file(path):
        return []
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("记录过大")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except RecursionError as exc:
        raise ValueError("记录嵌套过深") from exc
    validate_history(data)
    return data


def validate_history(data):
    if not isinstance(data, list) or len(data) > MAX_HISTORY:
        raise ValueError("记录格式无效")
    previous = None
    for index, item in enumerate(data):
        if not isinstance(item, dict) or set(item) != {"utc", "sample", "comparison"}:
            raise ValueError("记录字段无效")
        stamp = item["utc"]
        if (not isinstance(stamp, str) or not stamp.endswith("+00:00")
                or datetime.fromisoformat(stamp).isoformat() != stamp):
            raise ValueError("记录时间无效")
        s = item["sample"]
        if (not isinstance(s, dict) or set(s) != {*COUNTS, "scope", "by_reason", "handoff_state", "recovery"}
                or any(s[k] is not None and number(s[k]) is None for k in COUNTS)
                or s["scope"] not in SCOPES or s["handoff_state"] not in (*HANDOFFS, None)
                or s["recovery"] not in (*RECOVERIES, None)
                or not isinstance(s["by_reason"], dict)
                or any(k not in REASONS or not number(v) for k, v in s["by_reason"].items())
                or not isinstance(item["comparison"], str) or item["comparison"] not in COMPARISONS):
            raise ValueError("记录内容无效")
        rows, errors, trailing = s["rows"], s["errors"], s["trailing_errors"]
        if ((s["scope"] == "matching_counts" and (not rows or errors is None))
                or (s["scope"] == "no_rows" and rows != 0)
                or (s["scope"] == "unavailable" and rows is not None)
                or (errors is not None and (rows is None or errors > rows or sum(s["by_reason"].values()) != errors))
                or (errors is None and s["by_reason"])
                or (trailing is not None and (errors is None or trailing > errors
                                              or (errors == rows and trailing != errors)))):
            raise ValueError("记录的错误计数不一致")
        expected = compare_counts(s, previous)
        if index == 0 and len(data) == MAX_HISTORY:
            # Legacy full journals may refer to a baseline already evicted by the cap.
            item["comparison"] = expected
        elif item["comparison"] != expected or previous == s:
            raise ValueError("相邻记录与对比结论不一致")
        previous = s


def record(path, collect):
    check_file(path.with_suffix(path.suffix + ".lock"))
    with relay._exclusive_lock(path):
        data = read_history(path)
        # Capture under the same lock as the append to avoid out-of-order snapshots.
        sample = collect()
        item = dict(utc=datetime.now(timezone.utc).isoformat(), sample=sample,
                    comparison=compare_counts(sample, None))
        validate_history([item])
        prior = data[-1]["sample"] if data else None
        comparison = compare_counts(sample, prior)
        if prior == sample:
            return dict(saved=False, sample=sample, comparison=comparison, count=len(data))
        data.append(dict(item, comparison=comparison))
        data = data[-MAX_HISTORY:]
        if len(data) == MAX_HISTORY:
            data[0]["comparison"] = compare_counts(data[0]["sample"], None)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
                temp = Path(out.name)
                json.dump(data, out, ensure_ascii=False)
                out.flush()
                os.fsync(out.fileno())
            check_file(path)
            os.replace(temp, path)
        finally:
            if temp:
                temp.unlink(missing_ok=True)
        return dict(saved=True, sample=sample, comparison=comparison, count=len(data))


def inspect_status(args, tid):
    command = [sys.executable, "-X", "utf8", "-I", "-B", relay.__file__, "status"]
    if args.thread:
        command.extend(["--thread", args.thread])
    if args.host:
        command.extend(["--host", str(args.host)])
    compact = args.record or args.brief or args.compare
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE if compact else None)
    if result.returncode:
        if compact:
            raise StatusUnavailable
        raise SystemExit(result.returncode)
    status = json.loads(result.stdout)
    status["route_health"] = route_health(Path.home() / ".config/magpie/usage.jsonl", tid, status)
    return status


class StatusUnavailable(Exception):
    pass


def action_hint(status):
    state, receipt = status.get("handoff_state"), status.get("takeover")
    blocked = set(status.get("auto_blockers") or [])
    if receipt == "receipt_mismatch":
        return "回执不符。请核对目标对话，不要重复创建。"
    if state in ("reserved", "created") and (status.get("session_disabled") or "delivery_input_changed" in blocked):
        reason = "已取消自动交接" if status.get("session_disabled") else "派发后有新输入"
        delivery = "原目标已有回执" if receipt in ("claimed", "pending_confirmation") else "请核对原目标是否收到"
        return f"{reason}，{delivery}。先核对两边进度，不要重复创建。"
    if state == "created":
        return "目标对话已接手。" if receipt == "claimed" else "目标已创建，等待接手。不要重复创建。"
    if state == "reserved" or receipt == "pending_confirmation":
        return "已登记派发，等待确认。请查看原目标，不要重复创建。"
    if status.get("session_disabled") or state == "cancelled":
        return "本会话已取消自动交接。"
    if status.get("hard_stop") or "quota" in blocked:
        return "已触及额度限制，请保存进度并核实额度。"
    if blocked & {"pause_turn", "paused", "stopped"}:
        return "任务已暂停，等待用户决定。"
    if "completed" in blocked:
        return "任务已完成，无需交接。"
    if status.get("host_ready") is False:
        return "主机尚未就绪，请检查桌面端 Hook 审阅状态。"
    if "runtime_unobserved" in blocked:
        return "未观察到本会话的 Hook。请检查项目根目录和会话 ID，等待正常任务事件。"
    if "reload_required" in blocked:
        return "运行与安装版本不一致，请保存进度并重载宿主。"
    if status.get("auto_handoff") == "off" and not status.get("one_time_authorized"):
        return "自动交接已关闭。可查看 relay.py config --help。"
    if "offer_turn_changed" in blocked:
        return "提示来自上一轮，原摘要不能派发。请核对本轮输入和剩余工作。"
    if blocked & {"offer_model_changed", "offer_context_changed", "turn_or_model_mismatch", "plan_or_missing_model"}:
        return "请核对当前轮次、模型和计划模式，暂不派发。"
    if "active_subagents" in blocked:
        return "等待并行任务停写，再核对进度。"
    if "failed_turn" in blocked:
        phase = (status.get("last_failure") or {}).get("recovery")
        if phase == "awaiting_tool":
            return "请求已恢复，等待工具自然完成后复核。请勿重发。"
        if phase == "awaiting_success":
            return "等待同轮同模型的请求自然恢复，请勿发送探测请求。"
        return "本轮故障仍未解除，请核对最近一次失败。"
    if status.get("route_incomplete") or "route_incomplete" in blocked:
        return "最新路由未正常结束，请核实进度，不要重发。"
    if "max_sessions" in blocked:
        return "会话名额已用完，请保留进度。"
    if "unverified_turn" in blocked:
        return "本轮来源尚未核实。接手首轮请核对来源对话和接手回执，不要重发输入。"
    if blocked & {"conflict", "follow_conflict"}:
        return "编排与本轮记录冲突，请用 mission.py status --verbose 核对任务和持有者。"
    if blocked & {"checkpoint_required", "chain_without_progress"}:
        return "缺少本轮进展，请先核实新的验收证据。"
    if blocked == {"below_threshold"}:
        return "尚未达到交接阈值，继续当前任务即可，无需点击。"
    if state in ("offered", "offered_stop") and not blocked.difference(
            (state, "handoff_pending", "below_threshold")):
        return "已有自动提示，沿用原交接核对最新输入与进度，无需点击。"
    if blocked or not status.get("auto_eligible"):
        return "交接条件待核实。去掉 --brief 查看完整状态和阻塞原因。"
    return "已达到提示条件，等待自动流程核对剩余工作，无需点击。"


def describe(sample, comparison):
    def count(field):
        return str(sample[field]) if sample[field] is not None else "未知"
    line = (f"{COMPARISONS[comparison]}  |  路由 {count('rows')} · Hook {count('identified')}"
            f"  |  累计错误 {count('errors')} · 末尾连续错误 {count('trailing_errors')}")
    phase = {"awaiting_success": "等待请求恢复", "awaiting_tool": "等待工具确认",
             "recovered": "请求已恢复", "blocked": "故障未解除"}.get(sample["recovery"])
    return line + ("  |  " + phase if phase else "")


def brief_status(status):
    sample = observation(status)
    scope = {"all": "全局", "project": "当前项目", "off": "关闭"}.get(status.get("auto_handoff"), "待核实")
    if status.get("one_time_authorized"):
        scope = "本次授权"
    if status.get("session_disabled"):
        scope = "本会话已取消"
    lines = [f"自动交接（{scope}）  {action_hint(status)}", describe(sample, compare_counts(sample, None))]
    if status.get("failure_scope") == "historical":
        lines.append("最近的模型故障属于历史轮次，详情见完整状态中的 last_failure。")
    route = status.get("route_health") or {}
    if route.get("invalid_rows"):
        lines.append("路由日志有损坏或未写完的记录，仅列可读计数，暂不比较。")
    elif sample["scope"] != "matching_counts":
        lines.append({"partial_or_changed": "两次读取的计数不一致，暂不判断趋势。",
                      "no_rows": "未找到匹配的路由记录，无法判断历史故障。",
                      "unavailable": "路由日志不可读，无法判断历史故障。"}[sample["scope"]])
    if route.get("window_limited"):
        lines.append("路由计数只覆盖日志末尾 16 MiB。")
    if set(status.get("auto_blockers") or []) == {"below_threshold"}:
        remaining = [f"{v} {unit}" for key, unit in (("requests_remaining", "次请求"), ("tokens_remaining", "输入词元"))
                     if (v := number(status.get(key))) is not None]
        if remaining:
            lines.append("距离预警还差 " + " 或 ".join(remaining) + ("，以先到者为准。" if len(remaining) > 1 else "。"))
    return "\n".join(lines)


def brief_history(items):
    if not items:
        return "暂无记录。在项目根目录使用 --record 保存一次脱敏观测。"
    lines = [f"最近 {len(items)} 条观测（UTC，最新在前）"]
    for item in reversed(items):
        lines.append(f"{item['utc'][:19].replace('T', ' ')}  {describe(item['sample'], item['comparison'])}")
    return "\n".join(lines)


def compare_latest(status, history):
    """Only count changes since the last saved, comparable observation."""
    current = observation(status)
    prior = history[-1] if history else None
    previous = prior["sample"] if prior else None
    result = dict(baseline_utc=prior["utc"] if prior else None, sample=current,
                  comparison="insufficient", delta=None, action=action_hint(status))
    if not comparable(previous) or not comparable(current):
        return result
    delta = {k: current[k] - previous[k] if None not in (current[k], previous[k]) else None
             for k in ("rows", "identified", "errors", "hook_failures")}
    # An equal row count can mask a rotated window. Never report negative growth as new work.
    if (any(v is not None and v < 0 for v in delta.values()) or delta["errors"] > delta["rows"]
            or any(current["by_reason"].get(k, 0) < n for k, n in previous["by_reason"].items())):
        return dict(result, comparison="discontinuous")
    return dict(result, comparison=compare_counts(current, previous), delta=delta)


def brief_comparison(result):
    lines = [result["action"]]
    if not result["baseline_utc"]:
        lines.append("暂无对照记录。需要比较时用 --record 保存一次观测，之后再用 --compare。")
    else:
        when = result["baseline_utc"][:19].replace("T", " ")
        lines.append(f"与 {when} UTC 的记录相比，{COMPARISONS[result['comparison']]}。")
        changes = result["delta"]
        if changes is None:
            lines.append("两次观测无法连续比较。用 --brief 核对当前状态，原记录已保留。")
        else:
            lines.append("  ·  ".join(f"{label} {changes[key]:+d}" for key, label in
                         (("rows", "路由"), ("identified", "Hook"), ("errors", "路由错误"),
                          ("hook_failures", "Hook 执行失败")) if changes[key] is not None))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="查看 Pirten 交接状态。默认输出 JSON，仅 --record 写入脱敏记录。",
                                     epilog="先用 --brief 查看当前状态。需要留存时用 --record，稍后用 --compare --brief 查看变化。")
    parser.add_argument("--thread", metavar="ID", help="项目内的会话 ID，默认使用当前会话")
    parser.add_argument("--host", type=Path, help="桌面版 codex.exe 路径，用于只读核实 Hook 状态")
    parser.add_argument("--brief", action="store_true", help="用中文显示结果和操作建议，省略路径和标识")
    parser.add_argument("--limit", type=int, metavar="N", help="配合 --history 仅查看最近 N 条（1 至 100）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true", help="显式记录当前会话的脱敏观测，最多 100 条")
    mode.add_argument("--history", action="store_true", help="仅列出该会话的脱敏记录")
    mode.add_argument("--compare", action="store_true", help="只读对比当前状态与最近一条记录，不写入历史")
    args = parser.parse_args()
    tid = args.thread if args.thread is not None else os.environ.get("CODEX_THREAD_ID")
    if not relay.ID.fullmatch(tid or ""):
        parser.error("需要当前项目中的会话 ID")
    if args.history and args.host:
        parser.error("--history 仅读取历史，不能同时查询宿主")
    if args.limit is not None and (not args.history or not 1 <= args.limit <= MAX_HISTORY):
        parser.error("--limit 仅用于 --history，请指定 1 至 100 之间的整数")
    try:
        if args.record or args.history or args.compare:
            path = journal_path(tid)
            if args.compare:
                history = read_history(path)
                status = compare_latest(inspect_status(args, tid), history)
                if args.brief:
                    print(brief_comparison(status))
                    return 0
            elif args.history:
                status = dict(history=read_history(path)[-(args.limit or MAX_HISTORY):])
                if args.brief:
                    print(brief_history(status["history"]))
                    return 0
            else:
                status = record(path, lambda: observation(inspect_status(args, tid)))
                if args.brief:
                    message = "已记录" if status["saved"] else "观测未变，未重复记录"
                    print(f"{message}，共 {status['count']} 条。\n{describe(status['sample'], status['comparison'])}")
                    return 0
        else:
            status = inspect_status(args, tid)
            if args.brief:
                print(brief_status(status))
                return 0
    except StatusUnavailable:
        parser.error("无法读取会话状态，请核对项目根目录和会话 ID。仅回看记录可用 --history。")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        if args.history or args.record or args.compare:
            parser.error("无法读写诊断记录。请检查文件格式、大小和占用。保留原件，可单用 --brief 查看实时状态。")
        parser.error("无法读取或保存诊断。请检查项目目录、文件占用和历史记录格式。")
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
