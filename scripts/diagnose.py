"""Augment relay status with read-only Magpie transport evidence, even for older hosts."""
import argparse
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff"
sys.path[:0] = [str(PLUGIN / "skills/magpie-handoff/scripts"), str(PLUGIN / "hooks")]
import relay
from runtime import CANCEL, PERMANENT, TRANSIENT


def http_code(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def failure_reason(code, upstream, error):
    text = error if isinstance(error, str) else ""
    codes = {code, upstream}
    if relay.limit_error(text):
        return "quota"
    if CANCEL.search(text):
        return "cancelled"
    if re.search(r"\b(?:certificate|x509)\b|证书", text, re.I):
        return "permanent_certificate"
    if codes & {401, 403} or PERMANENT.search(text):
        return "permanent"
    if 499 in codes:
        return "client_closed"
    if codes & {408, 502, 503, 504} or TRANSIENT.search(text):
        return "transient_eof" if re.search(r"\beof\b", text, re.I) else "transient"
    return "unknown"


def session_rows(path, tid):
    """Match relay's 16 MiB window. Do not return other providers' or other chats' data."""
    key = tid.encode("ascii")
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 16 * 1024 * 1024))
        for line in stream:
            if key not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (isinstance(row, dict) and row.get("provider") in ("pirten", "pirten-fix")
                    and row.get("host") == "free.pirten.com" and row.get("ep") == "/v1/responses"
                    and tid in (row.get("native_session"), row.get("session"))):
                yield row


def route_health(path, tid, status):
    """HTTP success never clears a Hook failure or proves a same-turn retry."""
    total = errors = 0
    counts = Counter()
    failure = failed_stream = None
    try:
        for total, row in enumerate(session_rows(path, tid), 1):
            code = http_code(row.get("status"))
            upstream = http_code(row.get("upstream_status"))
            stream = (row.get("provider"), row.get("model"), row.get("kind"),
                      row.get("native_session") or row.get("session"))
            if code == 200 and row.get("upstream_status", 200) == 200:
                if (failure and failure["later_success_at"] is None and stream == failed_stream
                        and stream[1] and stream[-1] == tid):
                    failure["later_success_at"] = total
                continue
            errors += 1
            failed_stream = stream
            failure = dict(at=total, status=code, upstream_status=upstream,
                           reason=failure_reason(code, upstream, row.get("err")), later_success_at=None)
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
                routes_minus_identified=total - seen if matches and seen is not None else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread")
    parser.add_argument("--host", type=Path, help="Desktop codex.exe for relay status --host")
    args = parser.parse_args()
    tid = args.thread if args.thread is not None else os.environ.get("CODEX_THREAD_ID")
    if not relay.ID.fullmatch(tid or ""):
        parser.error("需要当前项目中的会话 ID")
    command = [sys.executable, "-X", "utf8", "-I", "-B", relay.__file__, "status"]
    if args.thread:
        command.extend(["--thread", args.thread])
    if args.host:
        command.extend(["--host", str(args.host)])
    result = subprocess.run(command, stdout=subprocess.PIPE)
    if result.returncode:
        return result.returncode
    status = json.loads(result.stdout)
    status["route_health"] = route_health(Path.home() / ".config/magpie/usage.jsonl", tid, status)
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
