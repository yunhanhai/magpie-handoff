# Pirten 会话交接 · Codex Desktop 试用版 0.2.0

用于 Windows 上经 Magpie 使用 Pirten 的本地桌面主会话。用量达到 **72 次模型请求尝试或最近一次输入 180,000 tokens** 时，在工具完成或下一条用户消息到来时提示模型整理进度。两项都是预警值，按用户描述的 100 次和 250K 上限留出余量，服务端的统计规则未经独立核实。

## Skill 的位置与安装

仓库同时包含 Codex 插件和独立的 `magpie-handoff` Skill。插件打包副本位于 `plugins/pirten-handoff/skills/magpie-handoff/`。本机实际维护的 Skill 源目录与 `local-dev-flow`、`ui-design-toolkit` 放在同一父目录，默认是 `D:\myTool\agent-skills\magpie-handoff\skills\magpie-handoff`。用户 Skill 目录只联接到这个源目录，避免继续使用项目工作区里的孤立副本。发布插件前应把源目录同步回本仓库的打包副本并运行测试。

在 Windows 的本地源码目录中，可以建立目录联接，让用户 Skill 目录直接跟随源码更新：

```powershell
$skillSource = (Resolve-Path -LiteralPath 'D:\myTool\agent-skills\magpie-handoff\skills\magpie-handoff').Path
$skillRoot = Join-Path $env:USERPROFILE '.agents\skills'
New-Item -ItemType Directory -Path $skillRoot -Force | Out-Null
$target = Join-Path $skillRoot 'magpie-handoff'
if (Test-Path -LiteralPath $target) {
    throw "目标已存在，请先核对来源：$target"
}
New-Item -ItemType Junction -Path $target -Target $skillSource | Out-Null
```

独立 Skill 的创建和校验遵循 Codex 的 `skill-creator` 流程。`skill-creator` 位于 `~/.codex/skills/.system/skill-creator`，它是创建和校验工具，不是这三个 Skill 的运行时安装目录。校验命令是 `python -X utf8 -B ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py <skill-directory>`。当前三个 Skill 的源目录分别位于 `D:\myTool\agent-skills\local-dev-flow\skills\local-dev-flow`、`D:\myTool\agent-skills\ui-design-toolkit\skills\ui-design-toolkit` 和 `D:\myTool\agent-skills\magpie-handoff\skills\magpie-handoff`。

## 先做一次手动测试

1. 确认 App 能调用 `python.exe`，需要 Python 3.9 或更新版本，仅使用标准库。本机测试时 Codex 自带程序版本为 `0.180.0-alpha.5.1`，Hooks 功能已开启。
2. [在本机打开插件详情](codex://plugins/pirten-handoff?marketplacePath=D%3A%5C%E5%B7%A5%E4%BD%9C%5C%E6%83%B3%E6%B3%95%5Ccodex-pirten-handoff%5C.agents%5Cplugins%5Cmarketplace.json)，选择安装。若链接未打开，或目录已移动，使用下方命令安装。两种方式选一种。
3. 在 App 的 **Settings → Hooks** 或输入框的 **Review hooks** 中，逐项审阅本插件的四个 Hook 和执行脚本。确认与本地源码一致后再信任。更新脚本后可能需要重新审阅。不要同时为桌面端启用朋友脚本中的自动交接逻辑。
4. 在一个新的本地项目对话中选择 `pirten-fix/…` 或 `pirten/…` 模型，单独发送 `立即生成 Pirten 交接`。这会消耗一次或多次真实模型请求。
5. 等当前回复结束。确认有五项必填摘要、（如适用）“已启用 Skills”行和写入成功提示，再打开答复中的新对话链接。核对工作目录、模型、权限和预填内容后手动发送。链接只预填文字，不能锁定模型。若链接未打开、摘要缺失或文件无法读取，可直接复制摘要到同项目的新对话。确认新对话能复述当前进度后再继续工作。

### 备用安装命令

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

- 检查会话记录中的桌面来源、主会话、工作目录、Magpie 供应商和事件中的模型前缀。该检查依赖本机别名约定，若将相同别名改指其他站点，需要同步更改筛选规则。使用其他模型时不会注入提示或存储计数。共享 Codex 配置的 CLI 及其他模型仍可能有运行 Python 做筛选的开销。无需改动 AGENTS.md、Magpie、Claude Code 或朋友的脚本。
- `PostModelRequest` 记录 sampling 请求，以请求 ID 和尝试序号去重，重试分开计算。输入直接取最近一次 `input_tokens`，不跨请求相加，不重复加缓存。每次提交消息时，从本地 Magpie 的 `~/.config/magpie/usage.jsonl` 末尾最多读取 16 MiB，筛选同会话、指定别名、`free.pirten.com` 和 `/v1/responses` 的记录，用较大计数补足已有会话。日志缺失、会话标识变化、压缩、重试和路由切换均可能使本地估算与服务端有差异。
- `PostToolUse` 和 `UserPromptSubmit` 可向模型追加交接提示。同一轮最多提示一次。若最后一次请求才越线且之后没有工具调用，`Stop` 只给出提醒。大段输出、网络失败和服务器提前拒绝均可能导致来不及交接，插件无法硬性拦截请求或在 HTTP 400 后恢复未写入的进度。
- 手动模式依赖模型在最后答复中生成约定标题、五项完整摘要，以及按需附加的“已启用 Skills”行。`Stop` 只写入符合格式且正文不超过 12,000 字符的摘要。每轮独立保存，已有文件不覆盖。项目根目录的 `HANDOFF.md` 保持原样。自动创建时首条消息直接包含摘要，可能没有对应的本地摘要文件。
- 计数库与摘要保存在 `$PLUGIN_DATA/<会话 ID>/`，本机默认目录为 `~/.codex/plugins/data/pirten-handoff-handoff-local/`。摘要为本地明文，可能包含项目细节。链接含本地路径，分享前请检查。脚本不自行联网，发送给模型的内容仍会通过当前供应商处理。
- 可在插件列表中停用或卸载。使用命令行卸载时，沿用上面的 `$codexExe`，运行 `& $codexExe plugin remove 'pirten-handoff@handoff-local'`。确认市场没有其他插件在用后，可运行 `& $codexExe plugin marketplace remove handoff-local`。卸载前保留所需摘要，勿删除其他插件数据。

## 已验证的范围

在市场根目录运行 `python -I -B -m unittest discover -s tests -v`。10 项测试覆盖来源筛选、阈值、重复事件、日志补计、链接、文件保护、自动提示和撤销等。

另在隔离的临时 CODEX_HOME 中，使用本机 App 自带的插件管理器及 App Server，通过标准输入输出模拟桌面客户端，模型响应来自本机 HTTP 测试服务。验证了安装、信任前后状态、四个 Hook、182,000 tokens 触发、手动触发、按轮次保存、链接参数解码、一次性自动提示和星驰模型名排除。未操作真实侧边栏，未验证实际点击、真实模型遵循格式的成功率、自动建聊和 Pirten 服务端上限。

[官方 Hook 事件与审阅说明](https://developers.openai.com/codex/hooks/) · [桌面端深层链接参数](https://developers.openai.com/codex/app/commands/#deep-links) · [手动安装插件与生命周期 Hook](https://developers.openai.com/plugins/build/plugins/#bundled-mcp-servers-and-lifecycle-hooks)
