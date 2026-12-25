# Pirten 会话交接 · Codex Desktop 试用版 0.3.0

用于 Windows 上经 Magpie 使用 Pirten 的本地桌面主会话。用量达到 **72 次模型请求尝试或最近一次输入 180,000 tokens** 时，在工具完成或下一条用户消息到来时提示模型整理进度。两项都是预警值，按用户描述的 100 次和 250K 上限留出余量，服务端的统计规则未经独立核实。

## 已经中断，只有旧会话链接

已安装独立 Skill 时，在同一项目的新对话里发送下方消息，并将占位文本替换为旧会话的实际链接。无需等 Hook 触发。

> 请用 $magpie-handoff 继续 codex://threads/旧会话ID 。先核对原始要求、最新决定、当前项目规则、已启用的 Skills 和实际改动，确认旧会话及子代理已停止写入，再从第一个未完成步骤继续。保留原授权边界，分别说明已验证和未验证的部分。

这条路径需要当前 App 能读取旧会话。只有交接文件时，使用保存时生成的提示词，先只读检查，再按需登记接手。

## Skill 的位置与安装

仓库同时包含 Codex 插件和独立的 `magpie-handoff` Skill。只需要通过链接或摘要接手时，可单独使用 Skill。需要请求计数和阈值预警时，请安装插件并审阅 Hook。

单独安装时，在仓库根目录运行以下 PowerShell 命令，把用户 Skill 目录联接到当前源码。若已有联接，请先核对它指向的源目录。若平时与 `local-dev-flow` 和 `ui-design-toolkit` 一起维护独立源码，请让联接指向统一源目录，并在发布前同步插件内的打包副本。

```powershell
$skillSource = (Resolve-Path -LiteralPath './plugins/pirten-handoff/skills/magpie-handoff').Path
$skillRoot = Join-Path $env:USERPROFILE '.agents\skills'
New-Item -ItemType Directory -Path $skillRoot -Force | Out-Null
$target = Join-Path $skillRoot 'magpie-handoff'
if (Test-Path -LiteralPath $target) {
    throw "目标已存在，请先核对来源：$target"
}
New-Item -ItemType Junction -Path $target -Target $skillSource | Out-Null
```

用 `skill-creator` 校验独立 Skill 时，在同一 PowerShell 会话中执行下列命令。

```powershell
python -X utf8 -B "$HOME/.codex/skills/.system/skill-creator/scripts/quick_validate.py" $skillSource
```

## 先做一次手动测试

1. 确认 App 能调用 `python.exe`，需要 Python 3.9 或更新版本，仅使用标准库。本机测试时 Codex 自带程序版本为 `0.180.0-alpha.5.1`，Hooks 功能已开启。
2. 在仓库根目录运行下方安装命令。已有相同版本的插件时，直接核对安装状态。
3. 在 App 的 **Settings → Hooks** 或输入框的 **Review hooks** 中，逐项审阅本插件的六个 Hook 和执行脚本。确认与本地源码一致后再信任。更新脚本后可能需要重新审阅。不要同时为桌面端启用其他脚本中的自动交接逻辑。
4. 在一个新的本地项目对话中选择 `pirten-fix/…` 或 `pirten/…` 模型，单独发送 `立即生成 Pirten 交接`。这会消耗一次或多次真实模型请求。
5. 等当前回复结束。确认有五项必填摘要、（如适用）“已启用 Skills”行和写入成功提示，再打开答复中的新对话链接。核对工作目录、模型、权限和预填内容后手动发送。链接只预填文字，不能锁定模型。若链接未打开、摘要缺失或文件无法读取，可直接复制摘要到同项目的新对话。确认新对话能复述当前进度后再继续工作。

### 本地安装命令

在 PowerShell 中进入包含本文件的市场根目录。以下命令会改变当前用户的 Codex 插件配置。先备份现有配置，若已有同名市场，先核对来源。请确保 CLI 与 App 使用同一个 `CODEX_HOME`。本机安装时可以使用正在运行的 App 自带的 codex.exe。

```powershell
$codexExe = (Get-Process -Name codex | Where-Object { $_.Path -like '*\resources\codex.exe' } | Select-Object -First 1).Path
if (-not $codexExe) { throw '请先打开 Codex Desktop' }
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$config = Join-Path $codexHome 'config.toml'
if (Test-Path -LiteralPath $config) {
    Copy-Item -LiteralPath $config -Destination "$config.before-pirten-$(Get-Date -Format yyyyMMddHHmmss).bak" -ErrorAction Stop
}
& $codexExe plugin marketplace add (Get-Location).Path
if ($LASTEXITCODE -ne 0) { throw '请检查本地市场路径' }
& $codexExe plugin add 'pirten-handoff@handoff-local'
```

如果插件列表没有刷新，待运行中的任务结束后重启 App，再到 Hooks 页面审阅。不要直接修改信任记录。

## 三条可单独发送的消息

| 完整消息 | 效果 |
| --- | --- |
| `立即生成 Pirten 交接` | 跳过阈值，提示模型按五项必填格式生成手动交接，可附“已启用 Skills”行，并清除待用的自动授权 |
| `允许 Pirten 在本会话自动新建对话并发送一次交接摘要` | 试验功能。达到阈值后提示模型先核实授权，再尝试使用 App 的 `create_thread` 创建一次同项目、同目录、同模型的本地新对话并发送摘要 |
| `取消 Pirten 自动交接` | 撤销尚未使用的自动授权，不会撤回已发送的内容 |

自动模式依赖模型、工具可用性和用户的明确授权。条件不符时提示模型回到手动方式。插件在发出自动提示时消耗授权，不能监督工具实际调用次数，无法保证创建成功、权限完全相同或一定只建一次。新会话不会继承自动授权。若创建结果不明，请先检查侧边栏，避免两边同时修改同一份文件。**建议先使用手动模式。**

## 适用范围与限制

- 检查会话记录中的桌面来源、主会话、工作目录、Magpie 供应商和事件中的模型前缀。该检查依赖本机别名约定，若将相同别名改指其他站点，需要同步更改筛选规则。使用其他模型时不会注入提示或存储计数。共享 Codex 配置的 CLI 及其他模型仍可能有运行 Python 做筛选的开销。无需改动 AGENTS.md、Magpie、Claude Code 或其他交接脚本。
- `PostModelRequest` 按每次请求尝试计数。相同请求 ID 和尝试序号只计一次，不同重试分别计算。缺少请求 ID 时仍计数，无法去重。每次提交消息时，从本机 Magpie 的 `~/.config/magpie/usage.jsonl` 末尾最多读取 16 MiB，筛选同会话、指定别名、`free.pirten.com` 和 `/v1/responses` 的记录。日志计数和 Hook 计数取较大值。缺失事件、重试、路由变化和日志截断均可能造成偏差。
- 子代理与主线程可共享会话 ID。`SubagentStart` 和 `SubagentStop` 记录开始与停止，插件把可识别的子代理请求纳入总数并单独列出。输入长度只看主线程最近的 `input_tokens`，补计时从主线程记录末尾最多读取 1 MiB。不会把共享日志最后一行当作主线程输入。缺少线程标识、记录或模型前缀时，子代理可能漏计。一次汇总答复可能涉及多次请求，插件无法确认供应商的额度算法。
- 当提醒触发且仍有子代理未报告停止时，本次只给手动入口，消耗已登记的一次授权。先核实写入状态，再让新对话接手。由 App 创建的本地独立对话可再次预警，需单独授权自动交接。
- `PostToolUse` 和 `UserPromptSubmit` 可向模型追加交接提示。同一轮最多提示一次。若最后一次请求才越线且之后没有工具调用，`Stop` 只给出提醒。大段输出、网络失败和服务器提前拒绝均可能导致来不及交接，插件无法硬性拦截请求或在 HTTP 400 后恢复未写入的进度。
- 手动模式依赖模型在最后答复中生成约定标题、五项完整摘要，以及按需附加的“已启用 Skills”行。`Stop` 只写入符合格式且正文不超过 12,000 字符的摘要。每轮独立保存，已有文件不覆盖。项目根目录的 `HANDOFF.md` 保持原样。自动模式要求模型先调用 `relay.py save` 保存到 `$CODEX_HOME/magpie-handoff/`，用 `check` 校验后再发送带文件路径和 SHA256 的提示词。读写接手前用 `check --claim` 登记，只读验收不登记。
- 计数库与手动模式的摘要保存在 `$PLUGIN_DATA/<会话 ID>/`，本机默认目录为 `~/.codex/plugins/data/pirten-handoff-handoff-local/`。摘要为本地明文，可能包含项目细节。链接含本地路径，分享前请检查。脚本不自行联网，发送给模型的内容仍会通过当前供应商处理。
- 可在插件列表中停用或卸载。使用命令行卸载时，沿用上面的 `$codexExe`，运行 `& $codexExe plugin remove 'pirten-handoff@handoff-local'`。确认市场没有其他插件在用后，可运行 `& $codexExe plugin marketplace remove handoff-local`。卸载前保留所需摘要，勿删除其他插件数据。

## 已验证的范围

在市场根目录运行 `python -X utf8 -I -B -m unittest discover -s tests -v`。27 项测试覆盖来源筛选、阈值、重复事件、日志补计、链接、文件保护、接手冲突、自动提示、撤销、主线程与子代理输入隔离、续接后的再次预警等。

在隔离的临时 CODEX_HOME 中，使用 App 自带的插件管理器及 App Server，通过标准输入输出模拟桌面客户端，模型响应来自本机 HTTP 测试服务。验证了安装、六个 Hook 的识别与信任状态、182,000 tokens 触发、工具完成后提醒、手动触发、按轮次保存、链接解码与回读、一次性自动提示和其他模型排除。子代理归属另用测试事件回放。真实 App 的独立新对话曾完成只读续接验收。尚未验证正式环境下临界值触发后自动建聊、发送、接手的完整流程，也未确认供应商上限。

[官方子代理说明](https://learn.chatgpt.com/docs/agent-configuration/subagents) · [官方 Hook 事件与审阅说明](https://learn.chatgpt.com/docs/hooks) · [桌面端深层链接参数](https://developers.openai.com/codex/app/commands/#deep-links) · [手动安装插件与生命周期 Hook](https://developers.openai.com/plugins/build/plugins/#bundled-mcp-servers-and-lifecycle-hooks)
