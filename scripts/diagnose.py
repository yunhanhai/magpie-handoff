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
    try:
        for total, row in enumerate(relay.session_rows(path, tid), 1):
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
    matches = total == status.get("route_requests") and errors == status.get("errors")
    scope = ("matching_counts" if matches else "partial_or_changed") if total else "no_rows"
    seen = status.get("identified_hook_requests")
    return dict(scope=scope, rows=total, errors=errors, by_reason=dict(counts), last_failure=failure,
                stream_errors=stream_errors, longest_error_run=longest, trailing_errors=trailing,
                routes_minus_identified=total - seen if matches and seen is not None else None)


REASONS = ("quota", "cancelled", "permanent_certificate", "permanent", "client_closed",
           "transient_eof", "transient", "stream_incomplete", "unknown")
SCOPES = ("matching_counts", "partial_or_changed", "no_rows", "unavailable")
HANDOFFS = ("idle", "offered", "offered_stop", "reserved", "created", "cancelled")
RECOVERIES = ("awaiting_success", "awaiting_tool", "blocked", "recovered")
COUNTS = ("rows", "errors", "identified", "hook_failures", "trailing_errors")
MAX_HISTORY = 100
MAX_BYTES = 128 * 1024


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
        if gap > 0 and prior > 0:
            if gap != prior:
                return "widening" if gap > prior else "narrowing"
            return "unchanged" if current["rows"] == previous["rows"] else "still_ahead"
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


def read_history(path):
    if not check_file(path):
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or len(data) > MAX_HISTORY:
        raise ValueError("记录格式无效")
    for item in data:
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
                or item["comparison"] not in ("route_ahead", "hook_ahead", "insufficient", "discontinuous",
                                               "caught_up", "widening", "narrowing", "still_ahead", "unchanged", "aligned")):
            raise ValueError("记录内容无效")
    return data


def record(path, collect):
    check_file(path.with_suffix(path.suffix + ".lock"))
    with relay._exclusive_lock(path):
        data = read_history(path)
        # Capture under the same lock as the append to avoid out-of-order snapshots.
        sample = collect()
        prior = data[-1]["sample"] if data else None
        comparison = compare_counts(sample, prior)
        if prior == sample:
            return dict(saved=False, sample=sample, comparison=comparison, count=len(data))
        data.append(dict(utc=datetime.now(timezone.utc).isoformat(), sample=sample, comparison=comparison))
        data = data[-MAX_HISTORY:]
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
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE if args.record else None)
    if result.returncode:
        if args.record:
            raise ValueError("无法取得会话状态")
        raise SystemExit(result.returncode)
    status = json.loads(result.stdout)
    status["route_health"] = route_health(Path.home() / ".config/magpie/usage.jsonl", tid, status)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread")
    parser.add_argument("--host", type=Path, help="Desktop codex.exe for relay status --host")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true", help="显式记录当前会话的脱敏观测，最多 100 条")
    mode.add_argument("--history", action="store_true", help="仅列出该会话的脱敏记录")
    args = parser.parse_args()
    tid = args.thread if args.thread is not None else os.environ.get("CODEX_THREAD_ID")
    if not relay.ID.fullmatch(tid or ""):
        parser.error("需要当前项目中的会话 ID")
    if args.history and args.host:
        parser.error("--history 仅读取历史，不能同时查询宿主")
    if args.record or args.history:
        try:
            path = journal_path(tid)
            if args.history:
                status = dict(history=read_history(path))
            else:
                status = record(path, lambda: observation(inspect_status(args, tid)))
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            parser.error("不能安全读取或更新本地问题记录，请检查目录、占用和原文件")
    else:
        status = inspect_status(args, tid)
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
