"""Local Windows Codex Desktop hook. Only the app can submit a chat."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/magpie-handoff/scripts"))
from relay import FIELDS, OPTIONAL_FIELDS, ID, new_chat, save

REQUESTS = 72
TOKENS = 180_000
ARM = "允许 Pirten 在本会话自动新建对话并发送一次交接摘要"
DISARM = "取消 Pirten 自动交接"
MANUAL = "立即生成 Pirten 交接"
TITLE = "## Pirten 交接摘要"


def identify(event, home, data):
    name = event.get("hook_event_name")
    agent = event.get("agent_id")
    child = bool(agent or event.get("agent_type"))
    if child and name not in ("PostModelRequest", "SubagentStart", "SubagentStop"):
        return
    if name in ("SubagentStart", "SubagentStop") and not agent:
        return
    model = event.get("model") or ""
    if not re.fullmatch(r"pirten(?:-fix)?/[a-zA-Z0-9_.+@-]+", model):
        return
    if not ID.fullmatch(event.get("turn_id") or "") or not event.get("transcript_path"):
        return
    path = Path(event["transcript_path"]).resolve()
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
            or tid == session or not (data / session / "counts.db").is_file()):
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


def previous_usage(path, tid):
    """Recover a lower bound for existing chats. Never add this to the hook count."""
    count = 0
    key = tid.encode("ascii")
    try:
        with path.open("rb") as src:
            size = src.seek(0, 2)
            src.seek(max(0, size - 16 * 1024 * 1024))
            for line in src:
                if key not in line:
                    continue
                try:
                    row = json.loads(line)
                    if (row.get("provider") not in ("pirten", "pirten-fix")
                            or row.get("host") != "free.pirten.com"
                            or row.get("ep") != "/v1/responses"
                            or tid not in (row.get("native_session"), row.get("session"))):
                        continue
                    count += 1
                except (ValueError, TypeError, AttributeError):
                    continue
    except OSError:
        pass
    return count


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


def guidance(count, tokens, link, auto, model, manual=False, child_note=""):
    how = (f"此次提醒允许尝试一次自动交接，仅本轮有效。先核实用户确实在本会话亲自发送过整条授权消息"
           f"「{ARM}」且没有撤销、没有待处理的新输入。仅当仍有未完成的已授权工作、用户没有要求停下、"
           f"可以确定当前本地项目、相同目录及模型 {model}，并且 App 提供创建对话工具时，"
           "先按 $magpie-handoff 的说明把五项必填摘要和可选的已启用 Skills 行用 relay.py save 落盘并核验。"
           "成功后，使用 Codex App 的 mcp__codex_app__create_thread 仅创建一次相同项目和目录的本地新对话，明确指定原模型。"
           "首条消息用 save 返回的 prompt 加原授权边界，不携带自动交接授权，不引用尚未生成的文件。"
           "让新会话核对实际进度后继续。核对工具返回的会话 ID 后报告链接并停止旧会话。"
           "结果不明时不要重试，提示用户先查找新对话。"
           "如创建前条件不满足，使用下方手动方式。"
           if auto else "仅提供手动入口，不得自行启动新会话。")
    action = ("用户主动要求交接。即使尚无进度，也按实际情况写明。" if manual else
              "若任务已全部完成，正常交付。否则在最近的安全停点收尾，不开启新任务。")
    return (f"Pirten 交接提示。已观察约 {count} 次请求，主会话最近输入约 {tokens} tokens。{child_note}"
            + action + "遵守用户最新要求，摘要只包含进度，排除密钥、私密原文和无关日志。"
            + how + "\n手动方式请在最终答复中严格按以下格式结尾，每项写明内容。"
            "插件会在 Stop 时保存这部分，勿自行覆盖 HANDOFF.md。保留链接原文。\n"
            + TITLE + "\n" + "\n".join("- " + f + "　" + hint for f, hint in zip(FIELDS, (
                "原目标与通过标准", "列出已改文件和关键函数", "已执行的命令、结果与未测项",
                "剩余任务和首个具体操作", "用户限制、已有改动和排查结论")))
            + "\n- " + OPTIONAL_FIELDS[0] + "　本轮实际读取或使用的 Skill 名称，没有就写‘无’。"
            + "\n[打开同目录的新对话](" + link + ")")


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def finish(message, note, link, tid, turn, cwd):
    if TITLE not in (message or ""):
        return {}
    body = (message or "").rpartition(TITLE)[2].strip()
    body = body.split("[打开同目录的新对话](")[0].strip()
    try:
        save(note, cwd, tid, turn, body)
    except FileExistsError:
        return {}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"systemMessage": "交接摘要格式、目录或 Git 检查失败，未完成保存。请保留回复并手动核对。"}
    notice = f"交接摘要已保存到 {note}"
    if link not in (message or ""):
        notice += "\n" + link
    return {"systemMessage": notice}


def handle(ev, home, data, usage):
    tid = identify(ev, home, data)
    if not tid:
        return {}
    name = ev["hook_event_name"]
    turn = ev["turn_id"]
    model = ev["model"]
    subagent = bool(ev.get("agent_id") or ev.get("agent_type"))
    folder = data / tid
    folder.mkdir(parents=True, exist_ok=True)
    note = folder / (turn + ".md")
    db = sqlite3.connect(folder / "counts.db", timeout=1)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS seen (request TEXT, attempt INTEGER, PRIMARY KEY(request,attempt))")
        db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT)")
        row = db.execute("SELECT data FROM state WHERE id=1").fetchone()
        s = json.loads(row[0]) if row else {"n": 0, "tokens": 0}
        result = {}
        if name == "PostModelRequest":
            # Count attempts, including compaction. Older or partial events
            # without a request ID cannot be deduplicated.
            request_id = ev.get("request_id")
            if request_id:
                added = db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)",
                                   (request_id, ev.get("attempt_number") or 1)).rowcount
            else:
                added = 1
            if added:
                s["n"] += 1
                if subagent:
                    s["subagent_n"] = s.get("subagent_n", 0) + 1
                value = (ev.get("token_usage") or {}).get("input_tokens")
                if not subagent and isinstance(value, int) and value > 0:
                    s["tokens"] = value  # Each thread has its own context window.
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
            line = ""
            if name == "UserPromptSubmit":
                line = (ev.get("prompt") or "").strip()
                n = previous_usage(usage, tid)
                if n > s["n"]:
                    s["n"] = n
                    s["tokens"] = previous_root_input(ev["transcript_path"]) or s["tokens"]
                if line == DISARM or line == MANUAL or s.get("auto") != model:
                    s.pop("auto", None)
                if line == DISARM:
                    s["mute"] = turn
                    result["systemMessage"] = "已取消本会话的自动交接。"
                elif line == ARM and s.get("asked") != turn and ev.get("permission_mode") != "plan":
                    s["auto"] = model
                    result = context(name, "本会话已登记一次自动交接。先不要新建对话，等收到本插件明确的交接提示再核对授权和条件。")
                    result["systemMessage"] = "已登记本会话的一次自动交接请求，可发送「取消 Pirten 自动交接」。"
            due = s["n"] >= REQUESTS or s["tokens"] >= TOKENS
            link = new_chat(ev["cwd"], note)
            if name == "Stop":
                if s.get("asked") == turn:
                    result = finish(ev.get("last_assistant_message"), note, link, tid, turn, ev["cwd"])
                elif due and s.get("mute") != turn:
                    result["systemMessage"] = (f"Pirten 已观察 {s['n']} 次请求，最近输入 {s['tokens']} tokens。"
                                               f"仍需继续时可发送「{MANUAL}」。")
            elif (due or line == MANUAL) and s.get("asked") != turn and s.get("mute") != turn:
                s["asked"] = turn
                active = len(s.get("active_subagents", []))
                auto = s.pop("auto", None) == model and ev.get("permission_mode") != "plan" and not active
                child_count = s.get("subagent_n", 0)
                child_note = f"已识别子代理请求 {child_count} 次。" if child_count else ""
                if active:
                    child_note += (f"有 {active} 个子代理尚未收到停止事件。先核实是否仍在写入，"
                                   "交接时列出未完成工作，确认停止写入后再接手。")
                result = context(name, guidance(s["n"], s["tokens"], link, auto, model,
                                                line == MANUAL, child_note))
                result["systemMessage"] = (f"已触发 Pirten 交接提醒，约 {s['n']} 次请求，"
                                           f"主会话最近输入 {s['tokens']} tokens。{child_note}")
        db.execute("INSERT OR REPLACE INTO state VALUES (1,?)", (json.dumps(s),))
        db.commit()
        return result
    finally:
        db.close()


def main():
    ev = json.load(sys.stdin.buffer)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    data = Path(os.environ["PLUGIN_DATA"]).resolve()
    usage = Path.home() / ".config" / "magpie" / "usage.jsonl"
    try:
        return handle(ev, home, data, usage)
    except (KeyError, TypeError, ValueError, AttributeError, OSError, sqlite3.Error) as exc:
        print("Pirten handoff skipped: " + type(exc).__name__, file=sys.stderr)
        return {}


if __name__ == "__main__":
    print(json.dumps(main()))
