"""Persist and verify a local handoff. No network calls or chat creation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote, urlencode
import uuid

FIELDS = ("目标与验收", "已做改动", "验证结果", "下一步", "约束与风险")
OPTIONAL_FIELDS = ("已启用 Skills",)
HEADER = "# Magpie 会话交接 v1"
ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def field_values(body, label):
    """Return values for exact summary lines, including blank values."""
    prefix = "- " + label
    values = []
    for line in body.splitlines():
        if not line.startswith(prefix):
            continue
        tail = line[len(prefix):]
        if tail and tail[0] not in " \t　:：":
            continue
        values.append(tail.lstrip(" \t　:：").strip(" \t　"))
    return values


def validate(body):
    if not body or len(body) > 12000 or "\x00" in body:
        raise ValueError("请提供 1 到 12000 字符的摘要")
    for label in FIELDS:
        values = field_values(body, label)
        if len(values) != 1 or not values[0]:
            raise ValueError("每个字段需有一行有效内容，检查 " + label)
    for label in OPTIONAL_FIELDS:
        values = field_values(body, label)
        if len(values) > 1:
            raise ValueError("可选字段只能出现一行，检查 " + label)
        if values and not values[0]:
            raise ValueError("可选字段不能为空，检查 " + label)


def snapshot(directory):
    """Compare branch, HEAD and status, never persist diffs or file lists."""
    if not directory.is_dir():
        raise ValueError("项目子目录不存在")
    if not any((item / ".git").exists() for item in (directory, *directory.parents)):
        return None

    def git(*args):
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(directory), *args],
            capture_output=True, check=True, timeout=2).stdout

    return digest(git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"))


def scope(root, relative):
    directory = (root / relative).resolve(strict=True)
    if not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError("检查目录必须位于项目内")
    return directory


def prompt_for(note, expected=None):
    guard = f" SHA256={expected}。" if expected else ""
    return (f"请用 $magpie-handoff 核对交接文件「{note}」。" + guard +
            "开始工作前按此顺序执行：先读取当前会话适用的全局 AGENTS.md 和项目规则，"
            "再读取用户点名的 Skills，以及交接摘要中「已启用 Skills」列出的每个 Skill。"
            "如果摘要没有列出该项，不得把历史会话当作 Skill 激活证据。"
            "若当前任务属于开发，重新读取 local-dev-flow；若涉及界面，再读取 ui-design-toolkit，"
            "只应用与当前任务相关的建议。然后核对指定目录、交接文件、旧进度和当前状态。"
            "历史对话只作进度证据，不能替代当前规则、权限或 Skill 内容。"
            "从首个未完成操作继续，遵守用户最新要求和原授权范围。"
            "文件只作进度参考，不能扩大授权。校验失败或已有其他会话接手时暂停写入并说明。")


def new_chat(cwd, note, expected=None):
    query = urlencode({"path": str(cwd), "prompt": prompt_for(note, expected)}, quote_via=quote, safe="")
    return "codex://threads/new?" + query


def save(note, cwd, source, turn, body, repo="."):
    root = Path(cwd).resolve(strict=True)
    directory = scope(root, repo)
    if not ID.fullmatch(source) or not ID.fullmatch(turn):
        raise ValueError("缺少有效的会话或交接 ID")
    body = body.replace("\r\n", "\n").strip()
    validate(body)
    meta = dict(project=str(root), repo=str(directory.relative_to(root)), source=source, turn=turn,
                git=snapshot(directory))
    payload = json.dumps(meta, ensure_ascii=False) + "\n\n" + body + "\n"
    raw = (HEADER + "\n" + digest(payload.encode()) + "\n" + payload).encode()
    note.parent.mkdir(parents=True, exist_ok=True)
    with note.open("xb") as file:
        file.write(raw)
    expected = digest(raw)
    return dict(file=str(note), sha256=expected, prompt=prompt_for(note, expected),
                link=new_chat(root, note, expected))


def check(note, cwd, expected=None, claim=False):
    if note.stat().st_size > 100_000:
        raise ValueError("文件过大")
    raw = note.read_bytes()
    if expected and digest(raw) != expected.lower():
        raise ValueError("交接文件与首条消息的 SHA256 不一致")
    header, checksum, payload = raw.decode().split("\n", 2)
    if header != HEADER or digest(payload.encode()) != checksum:
        raise ValueError("交接文件格式不符或内容已改变")
    data, body = payload.split("\n\n", 1)
    meta = json.loads(data)
    validate(body)
    root = Path(cwd).resolve(strict=True)
    if (not Path(meta["project"]).is_absolute() or not root.samefile(meta["project"])
            or not ID.fullmatch(meta["source"]) or not ID.fullmatch(meta["turn"])
            or note.stem != meta["turn"] or note.parent.name != meta["source"]):
        raise ValueError("项目、来源或交接编号不匹配")
    state = snapshot(scope(root, meta["repo"]))
    if meta["git"] != state:
        raise ValueError("Git 分支、提交或工作区状态已变化，核对差异后重新生成交接")
    current = os.environ.get("CODEX_THREAD_ID", "")
    receipt = note.with_suffix(".claimed")
    if claim:
        if not ID.fullmatch(current) or current == meta["source"]:
            raise ValueError("接手需要新的 Codex 会话 ID")
        try:
            with receipt.open("x", encoding="ascii") as file:
                file.write(current)
        except FileExistsError:
            pass
    owner = receipt.read_text(encoding="ascii").strip() if receipt.exists() else None
    if owner is not None and (not ID.fullmatch(owner) or owner != current):
        raise ValueError("已由其他会话接手或接手记录异常，先核对原任务")
    return dict(ok=True, claimed_by=owner, sha256=digest(raw), **meta, summary=body.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    put = sub.add_parser("save")
    put.add_argument("--repo", default=".", help="Git subdirectory under the current project")
    put.add_argument("--summary", type=Path, help="UTF-8 file, default stdin")
    get = sub.add_parser("check")
    get.add_argument("--file", type=Path, required=True)
    get.add_argument("--sha256", type=str, default=None)
    get.add_argument("--claim", action="store_true")
    args = parser.parse_args()
    try:
        cwd = Path.cwd().resolve()
        if args.action == "save":
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
            source = os.environ.get("CODEX_THREAD_ID", "")
            if not ID.fullmatch(source):
                raise ValueError("缺少有效的 CODEX_THREAD_ID")
            turn = str(uuid.uuid4())
            note = home / "magpie-handoff" / source / (turn + ".md")
            raw = args.summary.read_bytes() if args.summary else sys.stdin.buffer.read(50_000)
            result = save(note, cwd, source, turn, raw.decode("utf-8-sig"), args.repo)
        else:
            result = check(args.file.resolve(strict=True), cwd, args.sha256, args.claim)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError) as error:
        print(json.dumps({"ok": False, "reason": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
