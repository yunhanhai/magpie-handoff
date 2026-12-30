"""Recover one failed Desktop submit from local evidence. No chat API or synthetic prompt."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys


# The reviewed Desktop installation can still be running 0.4.1 during
# development. Never replace its contents to make a version check pass.
REVIEWED_041 = {
    ".codex-plugin/plugin.json": "6bfe9dcd1695d1723dc10b2ebe801a598356fa2c3ea3b5df1d1a6ce09d74cd26",
    "hooks/hooks.json": "e6fb6ac90b6e92e3ad767c8462152ad823ce4076951780f73e8bdf8a41710917",
    "hooks/handoff.py": "e92a4cee8ae6a654ff45f8634f6ee2920a7763c6b577d58af8a6a9079b2838cf",
    "skills/magpie-handoff/scripts/relay.py": "bc2cded9f7231cd8f9ca48bc6fddd32da0507b924dad6e16783f017ab3d7ba9e",
}


def require(value, reason):
    if not value:
        raise ValueError(reason)


def read_db(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2))


def submission(home, transcript, tid, turn, model, cwd, hook):
    require(hook.ID.fullmatch(tid) and hook.ID.fullmatch(turn) and hook.PIRTEN_MODEL.fullmatch(model),
            "需要当前桌面会话、轮次及模型")
    require(transcript.is_relative_to(home / "sessions") and transcript.name.endswith(tid + ".jsonl"),
            "会话记录不匹配")
    start = context = None
    with transcript.open("rb") as stream:
        for line in stream:
            item = json.loads(line)
            p = item.get("payload", {})
            if item["type"] == "event_msg":
                if p.get("type") == "task_started":
                    start, context = p, None
                elif p.get("type") in ("task_complete", "turn_aborted"):
                    start = None
            elif item["type"] == "turn_context":
                context = p
    require(start and context and start["turn_id"] == context["turn_id"] == turn
            and start["root_turn_id"] == turn and start["collaboration_mode_kind"] == "default"
            and start["turn_attribution"]["turn_trigger"] == "composer"
            and context["model"] == model and Path(context["cwd"]).samefile(cwd)
            and "pirten-handoff@handoff-local" not in context["disabled_plugin_ids"],
            "只允许当前未结束且未禁用插件的普通桌面主轮次")
    with read_db(home / "logs_2.sqlite") as logs:
        failure = logs.execute(
            "SELECT ts,feedback_log_body FROM logs WHERE thread_id=? AND target='codex_hook_timing' "
            "AND feedback_log_body LIKE '%event=\"UserPromptSubmit\"%plugin=\"pirten-handoff\"%' "
            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    require(failure and 0 <= failure[0] - start["started_at"] <= 6
            and "status=Failed failed=true" in failure[1], "本轮没有对应的提交失败记录")
    require(hook.auto_scope(home, cwd) != "off", "当前项目没有开启自动交接")
    folder = hook.project_dir(home, cwd) / tid
    with read_db(folder / "counts.db") as db:
        state = json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
    require(state.get("user_turn") and state["user_turn"] != turn and state.get("user_model") == model
            and state.get("handoff_state", "idle") == "idle"
            and not any(state.get(k) for k in ("disable_auto", "auto", "auto_offered", "hard_stop",
                                               "active_subagents", "reserved_note", "target_thread")),
            "已处理、已取消、模型变化或存在未完成的交接")
    with read_db(home / "thread_history_1.sqlite") as history:
        rows = history.execute(
            "SELECT turn_id,item_json FROM thread_items WHERE thread_id=? AND item_type='userMessage' "
            "ORDER BY rollout_ordinal DESC LIMIT 32", (tid,)).fetchall()
    require(rows and rows[0][0] == turn, "有更新的消息或缺少用户输入")
    pending = []
    for key, raw in rows:
        if key == state["user_turn"]:
            break
        content = json.loads(raw)["content"]
        require(len(content) == 1 and content[0]["type"] == "text", "需人工核对多段输入")
        text = content[0]["text"].strip()
        require(text and text not in (hook.ARM, hook.DISARM, hook.MANUAL), "不重放授权或控制指令")
        pending.append((key, text))
    else:
        raise ValueError("无法核对上一次成功处理的轮次")
    require(sum(key == turn for key, _ in pending) == 1, "本轮有追加输入")
    event = dict(hook_event_name="UserPromptSubmit", model=model, permission_mode="default",
                 session_id=tid, thread_id=tid, turn_id=turn, cwd=str(cwd),
                 transcript_path=str(transcript), prompt=pending[0][1])
    legacy = home / "plugins/data/pirten-handoff-handoff-local"
    require(hook.identify(event, home, legacy) == tid, "不是受支持的桌面会话")
    usage = Path.home() / ".config/magpie/usage.jsonl"
    routes = hook.usage_stats(usage, tid)
    require(not routes.limited and routes.total >= hook.thresholds(home, model)[0]
            and routes.total > state["n"] and routes.last_status == 200 and routes.last_ok is True,
            "缺少达到预警的实际路由记录，或已经中断")
    return event, legacy, usage


def installed_plugin(home, plugin):
    version = json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())["version"]
    cache = home / "plugins/cache/handoff-local/pirten-handoff"
    installed = cache / version
    if version == "0.4.2" and not installed.exists():
        installed = cache / "0.4.1"
        for name, expected in REVIEWED_041.items():
            require(hashlib.sha256((installed / name).read_bytes()).hexdigest() == expected,
                    "旧版安装副本和已核对的版本不一致")
    else:
        skill = "magpie-handoff" if version == "0.4.2" else "pirten-handoff"
        files = [name.replace("skills/magpie-handoff/", f"skills/{skill}/") for name in REVIEWED_041]
        for name in ("hooks/runtime.py", *(f"skills/{skill}/scripts/{script}.py"
                                          for script in ("mission", "diagnostics", "coordinator"))):
            if (plugin / name).exists():
                files.append(name)
        for name in files:
            require((installed / name).read_bytes() == (plugin / name).read_bytes(), "安装副本和源码不一致")
    return installed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--transcript", type=Path, required=True)
    parser.add_argument("--turn", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    plugin = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff"
    installed = installed_plugin(home, plugin)
    sys.path.insert(0, str(installed / "hooks"))
    import handoff
    event, legacy, usage = submission(home, args.transcript.resolve(strict=True),
                                     os.environ["CODEX_THREAD_ID"], args.turn,
                                     args.model, Path.cwd(), handoff)
    if not args.retry:
        return {"verified": True, "turn": args.turn, "version": installed.name, "retry": False}
    raise ValueError("不再重放提交事件。请使用 relay.py status --host 核验并按恢复流程接续。")


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, IndexError) as exc:
        sys.exit("未恢复提交事件：" + str(exc))
