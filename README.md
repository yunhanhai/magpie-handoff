# Pirten 会话交接 · Codex Desktop 候选版 0.11.4

在 App 项目根目录打开 PowerShell，把 `$repo` 指向候选仓库。以下命令无需安装候选插件。

```powershell
$diagnose = Join-Path $repo 'scripts\diagnose.py'
python -X utf8 -I -B $diagnose --brief
python -X utf8 -I -B $diagnose --record --brief
python -X utf8 -I -B $diagnose --compare --brief
python -X utf8 -I -B $diagnose --history --limit 5 --brief
```

日常只需运行第一条，查看当前阻塞原因和下一步。需要跟踪变化时，再用第二条保存一次脱敏观测。在正常工作产生进展后用第三条查看增量。最后一条回看最近五条。排查同一项目的其他会话时加 `--thread <会话ID>`。简报省略对话内容、目录和会话标识。只有 `--record` 写入历史。去掉 `--brief` 可读 JSON。

0.11.4 在派发前核对本轮主会话的模型和计划模式。预留后发生撤销或追加输入时，保留原发送登记，阻止新的接手。若目标已经创建，只核对原目标并登记真实结果，切勿重发。若目标已接手，取消无法收回既有回执，请先核实两边的实际进度。上一轮的模型故障单独标注，当前轮只按当前证据给出建议。

### 自动建聊后没有用户来源

仅在原会话刚收到普通任务、尚未建档就交接时使用。若已有移交标记，请按原任务执行 `resume`。在 App 根目录确认来源已停写，完成校验和接手，按原 `work-<来源轮次ID>` 建档后查看 `status --verbose`。若接手首轮的 `source_review.count` 为零，先用 `read_thread` 核对来源最后一轮原话。用当前首轮的桌面记录绝对路径作为 `$transcript`，用当前执行项编号作为 `$task`，`$common` 包含原 `--project` 和 `--id`。

```powershell
$mission = Join-Path $repo 'scripts\mission.py'
python -X utf8 -I -B $mission reconcile @common --task $task --session $env:CODEX_THREAD_ID --include-handoff $transcript
python -X utf8 -I -B $mission status @common --verbose
```

核对通过后，原始用户输入的各行会列入 `pending`。按正常流程用另一条 `reconcile --review-file` 逐行映射。此操作只登记原始来源，不补发提交、不登记授权、不替代验收。来源有新轮次、存在多条输入、指纹不符、目录或回执不符时保留原状态，回到来源对话人工核实。

### 上一批改动

0.11.3 将接手与派发分开判断。中间会话已经接手，并不代表下个会话已经接手。交接提示后收到同轮补充时，须先核实新输入再重新保存摘要。模型变化或转入计划模式后，原提示不能继续派发。目标先接手并开始工作时，来源仍能登记与回执完全一致的目标，不能重复派发。

0.11.2 修复了自动交接提示发出后连续短暂失败导致派发一直等待的问题。新会话先接手时，来源会话仍可登记同一目标。维护脚本支持按需保存和回看脱敏诊断。候选分支与现用 0.11.1 分开，Hook 修复需升级并通过宿主审阅后生效。

0.11.1 将 Skill 更名为 $pirten-handoff，自动交接仅接受 https://api.pirten.com/v1。切换前后同一会话的路由记录合并统计，旧地址仅用于读取历史记录。旧版 $magpie-handoff 的交接提示保留兼容识别，继续使用原状态目录。派发前复查主会话路由，遇到断流或额度错误时保留现场。迟到的旧轮次事件不再覆盖当前上下文。

0.11.0 汇总 0.9.7 至 0.10.2 的编排改动。下列能力提供离线回归，真实桌面多会话协作仍须按授权单独验收。

| 阶段 | 主会话可做的操作 |
|---|---|
| 0.9.7 | 退回或重排时一并改派，在名额不足时保留原结果和失败依据 |
| 0.9.8 | 用 [context 恢复进度](#恢复进度与调整任务)，核对每次决定和下一步 |
| 0.9.9 | 按下游深度选择就绪项，拆分或合并未开工的任务 |
| 0.10.0 | 跟踪所有持有者，收集并[批量审查回传](#批量审查和返工) |
| 0.10.1 | 同一计划内允许[并行只读审查](#并行只读审查)，保留写入互斥 |
| 0.10.2 | 用 watch 校验文件内容，阻止过期证据、重复结论和缺项终验 |
| 0.11.0 | 组合验证长链交接、深层依赖、预算耗尽、执行中断与旧格式接续 |

0.9.6 增加[等待与收回未完工作](#等待与收回未完工作)。主会话可短时等待状态变化，发现执行轮次已结束但没有交付时会提示核查。执行方遇到跨分支调整可停写交回，保留检查点和待复核输入。

0.9.5 支持[调整已发布的计划](#调整已发布的计划)。主会话可以按最新授权调换混合计划的执行者、调整依赖、追加联合验收，并一次处理多条影响同一分支的纠正。

0.9.4 的[主任务编排](#主任务编排)支持仅交付分析、主会话自办、独立执行和混合计划。可按依赖选择就绪项，暂留待审结果，核实局部阻塞后继续无关分支。每次仍只允许一个写入者。

0.9.3 增加只读的 [会话状态摘要](#会话状态摘要)。主会话、正在执行的会话和已交还工作的旧会话能分别看到自己的下一步。此入口不建聊、不接手、不回收过期派发。

0.9.2 为每条在途交接保留接手名额。主会话异常接管不能占用执行方已登记的名额。强制重排执行任务时，若本机存在桌面记录，必须先确认执行会话已经结束。返工前同时检查执行名额和剩余派发次数。

0.9.1 修复主会话已派发、执行会话尚未绑定时收到新要求的冲突。主会话核对并提交来源变更后，旧预留原子撤销。已回传的独立执行会话停止接收后续无关输入，已纳入的来源仍保留校验。已确认的主会话仍接收新要求。

0.9.0 增加可选的[主任务编排](#主任务编排)。主会话可以先跨多次会话分析，再发布计划。执行会话各自交接，结果逐项回到主会话审查。包含 0.8.4 的断流修复。

0.8.4 单独核对 HTTP 响应和流式结束状态。双端 HTTP 200 但记录了错误或明确异常结束时，计入路由异常，保留请求总数及上游 200 统计。备用恢复拒绝包含此类异常的记录。用量未知本身不代表断流。

用于 Windows 上经 Magpie 使用 Pirten 的本地桌面主会话。用量达到 **78 次模型请求尝试或最近一次输入 180,000 tokens** 时，在工具完成或下一条用户消息到来时提示模型整理进度。两项都是预警值，按用户描述的 100 次和 250K 上限留出余量，服务端的统计规则未经独立核实。

0.8.3 修复同轮多次临时故障恢复后仍滞留手动交接的问题。已授权的自动派发仍须满足轮次、模型、并发、版本、任务预算与独占登记检查。手动备用链接以两个 ID 定位文件，避免复述长串中文百分号编码。自动派发保留原完整提示及 SHA256。

0.8.2 在 Windows 上核实扩展路径和普通路径指向同一文件或目录后，共用会话目录检查和项目计数。升级前已经分开的记录仍需人工核对，避免合并重复计数。验收时分别检查六项审阅、自然事件的运行版本和当前项目的计数增长。

## 0.8.0 升级与持续执行

升级前在 App 项目根保存当前会话的 doctor JSON。安装预览记录活动会话及各自最近的事件版本。应用前对照预览的包摘要、活动会话、运行版本和缓存基线。正在使用旧缓存的进程若还能进入 0.8.0 的 Python 回调，会保留计数和取消操作，暂停新的停止复核和派发，每轮提醒一次停写重载。宿主在执行前拒绝时，需通过独立 Skill 的 doctor 从保留日志和计数库核对并手动保存。0.7.0 及更早的旧进程只能走外部核对路径。

在受影响工作停写后重新加载宿主。下一次真实任务在同一对话自然产生事件时运行 doctor --host 并提供 --baseline。health.cross_turn 核对不同轮次、当前安装版本、同一模型的提交及模型和工具事件增量、去重主请求增长、新进程六项审阅和失败记录。只有 verified 支持该会话本次跨轮结论。新对话须另立基线。health.unrecovered_hooks 逐项列出缺少后续同类事件的故障。failure_ms_range 仅说明日志中的耗时范围。during_past_unsent 标出已过且无发出记录的提醒点，排查时须核对当时设置、暂停和失败原因。

普通任务按环境拆分验收，紧邻的中断轮可用 reconcile --include-interrupted 单独纳入。追加独立步骤可在复核文件的 new_tasks 数组提供 id、title、after，并用 append 指向新编号。每项均需对应输入行。handoff_slots 显示保留待执行步骤后的可移交名额。近期输入增长突增会提前提示整理，实际提醒、交接阈值及停止上限按现有设置执行。

## 当前供应商边界

六项 Hook 由宿主全局加载，其他模型也可能有 Python 启动开销。自动行为只接受 Codex Desktop、Magpie 和本地 providers.json 中唯一指向 https://api.pirten.com/v1 的 pirten 或 pirten-fix 路由。允许末尾带一个斜杠。仅填写别名或主机名、停用、地址缺失、配置损坏、重名、切换到其他 API 时跳过，不写计数、不注入提示。检查基于本机配置，无法证明网关后续转发的实际目的地。独立 Skill 仍可按明确指令用于本地保存、核对和任务编排，不调整 API 或模型设置。

在 App 项目根执行下列只读检查。首次输出可保存到项目外，等正常业务产生新事件后再对比。新进程的信任与旧会话的运行证据分别查看。

~~~powershell
$relay = "$HOME\.agents\skills\pirten-handoff\scripts\relay.py"
$base = Join-Path $env:TEMP ("pirten-" + $env:CODEX_THREAD_ID + ".json")
python -X utf8 -I -B $relay doctor | Set-Content -LiteralPath $base -Encoding utf8
# 有新业务进展后再查。已知具体编排时可追加 --expect-mission 和对应 ID。
python -X utf8 -I -B $relay doctor --baseline $base
~~~

看 health.growth、issues 和 actions。没有子代理或没有停止时，对应事件没有记录很正常。路由先到、匿名请求以及日志保留范围也会产生差额。只有相同会话的观测可以比较，路由增长不等于 Hook 恢复。budget 按最近四次在途输入变化、暂时失败及剩余任务估算准备空间。启用过程提醒的在途编排每轮最多收到一次提前整理提示，固定提醒和正式交接优先，阈值和授权不变。

## 开发与测试的永久约束

执行前先读 [项目规范](AGENTS.md) 和 [Skill 核心指令](plugins/pirten-handoff/skills/pirten-handoff/SKILL.md)。所有语言、模型、工具、脚本、子智能体和后台任务均禁止向真实模型发送固定回复、要求不用工具的空任务或无实质内容的探针。临时会话仍会产生服务端记录。禁止通过更换参数、入口或提示词规避。

1. 在仓库根运行 `python -X utf8 -I -B scripts/verify.py`。先静态检查永久约束、脚本和示例，再运行全套离线单元与集成测试。测试使用临时目录、模拟事件、脱敏日志和本地协议数据。禁止连接供应商、回退到真实服务或为测试建聊。新增入口须审查其子进程和网络行为。
2. 查安装问题用 CLI 帮助、版本、配置和只读 `status --host`。查交接问题用事件回放、摘要校验和本机数据库。前者只向 App Server 发初始化和 Hook 列表查询，不创建会话。失败时保留错误，不补发送请求。
3. 确需在线端到端验证时，先确定授权内的真实任务、可核验的结果和可恢复的会话。按需使用工具，记录会话位置、结果和范围。禁止临时会话和形式化工具调用。条件不足就跳过，记录原因和未验证项，继续其他工作。测试结果不得替代正式验收。

离线入口分离临时主页、Codex 目录和测试状态，审计器随受支持的 Python 子命令递归加载。系统临时目录在 Git 仓库内时，优先使用外置状态根下的临时目录，也可以预先指定仓库外的 TMPDIR。这是项目进程级防护，不能替代操作系统的网络隔离。

## 逐项验收

桌面编排使用 [Skill 中的逐行复核流程](plugins/pirten-handoff/skills/pirten-handoff/SKILL.md#执行与交接)。从当前会话认领轮次开始，用 reconcile 对照每一行用户输入。后续追加或改动自动进入 pending，需按用户原意归入已有或新增验收项。只持久化定位、指纹和人工核对的脱敏映射。最终交付必须再次核对当前 revision。coverage 分开显示缺项、未运行、失败和明确允许跳过的项。resolved 包含有依据的豁免，complete 只表示所有项均有通过证据。

将脱敏后的需求逐项写进项目外的 UTF-8 文件，交给 `init` 或 `begin` 的 `--requirements-file`。每个非空行是一项独立要求。计划的每条 `acceptance` 对应一个可观察的结果。指定环境时在需求和验收项前加 `[production]`、`[isolated]`、`[test]` 或 `[review]`。脚本也识别“正式环境实测”等常见写法。没有指定环境的验收项可用任一适当证据。

运行 `status --verbose` 核对 `requirement_list` 和 `task_list`。假设当前任务的第一项是回归测试，第二项是正式宿主实测，分别对应总需求的第 2、3 项。证据文件的结构如下，提交时填写实际检查结果。

```json
[
  {"kind":"suite","value":"测试报告及结果","status":"passed","covers":[1],"requirements":[2],"scope":"test"},
  {"kind":"host","value":"正式宿主可核对的事件及结果","status":"passed","covers":[2],"requirements":[3],"scope":"production"}
]
```

- 两组编号均从 1 开始。已关联桌面来源的任务每条证据只对应一个验收项和至多一项原始要求，需分别写出实际观察和环境。单项可按既有规则省略编号。脱机旧编排保留原格式。
- `coverage.missing_acceptance` 列出各任务还缺的最终验收项，`missing_requirements` 列出尚无最终证据的原始需求。每次完成都检查当前任务，最后一项还检查整个编排。漏项、环境不符或明确的部分完成结论会拒绝本次全通过提交，保留任务、进度和名额。先检查错误，取得证据后再提交。
- 仅有新进展时用 `checkpoint`。它为停止复核提供一次进展依据，不能代替最终验收。确有阻塞时按实际情况登记 `failed` 或 `not_run`。修正原因后再按中断恢复规则处理。已封存的编排保持原状。
- 脚本能检查编号和声明的环境，无法自动证明证据真实，也无法识别所有自然语言中的遗漏。规划和收尾时都要回看用户原话。验收范围变化后重新检查受影响的证据。

## 维护、升级与恢复

预览显示文件摘要及可能受影响的活动会话。升级器按最新轮次核对，发布前再查一次。有其他活动会话时拒绝切换。只有维护工作已经验证、保存和备份，且本轮可以结束并重载时，才在安装命令加 --maintenance-thread $env:CODEX_THREAD_ID。该参数不能豁免其他会话。它不保证热更新。保持稳定的 Hook 命令，按版本审阅整个分发包，不从已受信入口执行未经审阅的新版本。若旧会话显示版本落后或停滞，先保留进展，等受影响的工作停止写入后重载宿主，复核六项信任及自然产生的事件。不得为切换版本中断其他工作。

任务关联确实丢失时，先在 App 项目根核实可信的当前轮次和在途任务，使用 mission.py relink，传原 --project、--id、--task、当前 --session 和 --turn。它不领用新名额、不恢复旧进展额度、不覆盖冲突。已有计数的首轮若最新模型 Hook 失败、后续路由领先，且同轮真实提交、任务、模型、进展和持续授权均可核验，也可按下文 recover 流程只预览，再在满足条件时登记一次。已有计数和事件保持不变。

在唯一维护仓库根执行以下检查。初装仍走下文的本地市场。升级已有安装时先备份配置、安装版本和本机状态，确认没有其他正在运行的受影响会话。使用桌面版 codex.exe。版本目录只增不改，旧版本仍在磁盘也可能被已运行的宿主拒绝。新缓存可见后，在官方 /hooks 逐项核对六项的插件来源、实际路径、Python 命令和超时。审阅前不会获得信任。不要为升级结束其他会话或直接修改信任记录。

~~~powershell
$preview = Join-Path $env:TEMP ('pirten-preview-' + [guid]::NewGuid() + '.json')
python -X utf8 -I -B .\scripts\upgrade.py | Set-Content -Encoding utf8 -LiteralPath $preview
Get-Content -LiteralPath $preview
# 核对预览及回退材料后安装
python -X utf8 -I -B .\scripts\upgrade.py --apply --preview-file $preview
$exe = (Get-Process codex | Select-Object -First 1).Path
& $exe --no-daemon --no-alt-screen --sandbox read-only
# 从官方审阅界面逐项审阅，退出后在实际 App 项目根运行
$relay = "$HOME\.agents\skills\pirten-handoff\scripts\relay.py"
python -X utf8 -I -B $relay status --host $exe
~~~

当旧版因接口变更在计数前退出，只有当前维护会话活动且没有版本记录时，可在预览和安装时均追加 `--maintenance-thread $env:CODEX_THREAD_ID --observe-live`。脚本在 Windows 上只读观察当前桌面宿主自然启动的 Hook，核对进程来源、入口、参数、活动轮次和版本。未观察到时保留原安装。此证据不能代替事件计数或信任审阅。

升级脚本仅处理已安装的本地市场插件。预览和安装都会检查永久约束与自动化入口。新版本先核实文件清单并在缓存旁暂存，校验后一次重命名，同版内容不同或版本倒退均拒绝。再次预览应为 `unchanged`。核对独立 Skill 联接与分发源一致，再分别记录新宿主六项信任状态和真实任务自然产生的事件版本。隔离宿主实测，0.5.0 进程在升级前事件成功，0.6.0 出现后以及审阅完成后原进程均失败。新宿主六项可信且事件恢复。避免在有其他活动会话时升级。回退需在停止受影响的工作后把本次新增版本完整移出缓存，再用原版逐项审阅并核对事件。历史数据库原位保留，配置只恢复需要回退的项目，勿整体覆盖审阅记录。

| 查询字段 | 判断方法 |
| --- | --- |
| cached_versions、installed_version、cli_version、version_check | 缓存版本、最高本地版本、所用脚本版本，以及运行回调和最高缓存的匹配状态。`version_check.status=version_mismatch` 时先停写并重载宿主，不能继续自动交接 |
| host_ready、hooks、runtime_version | --host 启动独立只读探测，查询 hooks/list。每个事件记录实际脚本版本、时间和次数。空值表示无证据。旧版没有心跳，不能从配置推断已加载 |
| user_submissions、identified_hook_requests、route_requests | 分别为新版观察到的提交事件、去重请求尝试和路由。App 接手不计作用户提交 |
| during_count、next_during_request、stop_remaining、stop_blockers | 仅在指定请求的工具回调提示，错过不补发。停止复核必须有剩余预算 |
| last_failure、logged_hook_failures、hooks.*.logged_failures | 请求失败和宿主执行失败分开。日志按会话和插件过滤，保留范围有限 |
| intake、mission_detail、auto_blockers、handoff_state、source_thread、target_thread、takeover | 核对任务、未完项、自动交接门槛、实际派发和接手回执。auto_eligible 只是快照，创建前仍需独占登记 |

### 多供应商扩展设计（未启用）

将来每条配置须明确选择供应商 ID、路由别名、规范化的实际服务地址、模型和启用范围。先校验本机路由唯一且与配置完全一致。禁用、地址含凭据、重名、冲突或地址未知时跳过。每条配置独立选择关闭、只观测、提醒、持续执行或交接，新增配置默认关闭。只记录非敏感身份摘要。

以配置身份摘要、项目路径摘要、线程为计数和回执的联合键。每条配置分别持有请求和上下文预算、提醒、停止上限、错误分类与恢复策略。授权绑定来源配置、目标配置、模型、项目和轮次，预留、派发及接手均重查。模型或路由变更立即停用该次自动操作，旧账只读留存。沿用当前 Pirten 状态时先确认原身份唯一，无法归属时保留历史、人工复核。上线前离线覆盖同名异址、切换模型、并发、错误恢复和跨配置回执拒绝。

### 排查路由报错但 Hook 没有失败事件

在 App 项目根运行维护仓库的只读命令。将 `$repo` 设为仓库路径，以下示例适用于仓库位于项目的 `pirten-handoff` 子目录时。可选的 `--host` 和 `--thread` 沿用 `relay.py status` 的用途。这个命令独立于已审阅的插件目录，运行时无需更新插件。

```powershell
$repo = (Resolve-Path .\pirten-handoff).Path
$diagnose = Join-Path $repo 'scripts\diagnose.py'
$status = python -X utf8 -I -B $diagnose | ConvertFrom-Json
$status | Select-Object runtime_version, logged_hook_failures, last_failure, route_health, during_sent, stop_blockers, auto_blockers | ConvertTo-Json -Depth 6
```

先查 `logged_hook_failures` 判断宿主执行脚本时是否报错，再查顶层 `last_failure` 判断模型失败事件是否已解除。Magpie 内部重试可能只在路由日志留下记录。即使 `route_gap` 已补到零，路由数和收到的带 ID 事件数仍可能不同。

- `route_health.by_reason` 按原因计数。同为 502，`transient_eof` 表示连接提前结束，`permanent_certificate` 表示证书错误。后者需要排查证书。499 只表明客户端关闭连接，单凭状态码无法认定用户主动取消。
- `route_health.last_failure` 只显示最近一条可见失败的序号、时间（若可用）、状态码与分类。`later_success_at` 是随后首次出现相同会话、供应商、模型及会话类型的成功路由序号。它无法证明同一请求、同一轮重试成功，也不会清除取消、额度或其他阻塞状态。
- `scope=matching_counts` 表示最近 16 MiB 中可见的本会话路由数和错误数与状态快照一致。此时若有去重表，`routes_minus_identified` 显示路由数减去带 ID 的请求数。计数差不能直接用作失败次数。
- `partial_or_changed` 表示两次读取的计数不一致，或可见记录中混有损坏行。`invalid_rows` 统计带本会话标识但无法解析的行，`window_limited` 表示只检查了日志末尾 16 MiB。`no_rows` 和 `unavailable` 分别表示没有可读匹配记录和日志不可读。缺少记录时无法判断历史故障。
- 顶层 `failure_scope=historical` 表示最近的模型失败属于旧轮次。保留 `last_failure` 便于追溯，简报和新增观测不会把旧故障当成本轮待恢复事项。会话级额度限制仍有效。

### 按会话记录和回看

`--history --limit N` 支持 1 至 100 条。JSON 按记录顺序返回，中文简报把最新记录放在最前。回看不依赖实时日志或计数库。历史中的故障状态对应采样时刻，当前任务是否已完成要看实时简报。发现重复字段、计数矛盾或文件损坏时保留原件，停止写入。

在 App 项目根运行上面的诊断脚本。使用 `--compare` 只读对比最近一次记录与当前状态。结果含基线时间 `baseline_utc`、当前脱敏观测 `sample`、对比结论 `comparison`、增量 `delta` 和下一步 `action`。没有基线、任一端证据不足、计数回退或错误分类显示记录不连续时，`delta` 为空。核实变化后，按需用 `--record` 保存新的基线。

```powershell
python -X utf8 -I -B $diagnose --record
python -X utf8 -I -B $diagnose --compare
python -X utf8 -I -B $diagnose --history
```

每个会话在项目外的状态目录中保留最近 100 条不同于上一条的观测，文件名为 `diagnostic-history.json`。记录只含 UTC 时间、计数、预设分类和交接恢复状态，不含会话 ID、对话、模型、路径或错误原文。连续相同的样本返回 `saved=false`。并发记录按获得锁的顺序采样，写入失败保留原文件。发现损坏、链接或超限文件时先核对原文件。`--history` 只读该文件，不查询宿主、路由日志或计数库。

| comparison | 读法 |
| --- | --- |
| `aligned`、`route_ahead`、`hook_ahead` | 两数相等、路由较多、带 ID 的 Hook 请求较多。单次差值不足以认定漏记 |
| `unchanged`、`still_ahead` | 前者没有新的请求进展，后者是在计数增长后路由仍领先相同数量 |
| `widening`、`narrowing`、`caught_up` | 路由领先差值扩大、缩小，或原有差值已经归零 |
| `hook_widening`、`hook_narrowing`、`hook_still_ahead` | Hook 计数领先的差值扩大、缩小，或有进展但仍领先相同数量 |
| `insufficient`、`discontinuous` | 证据缺失或读取时发生变化，或计数发生倒退。不要跨缺口推断趋势 |

例如路由数和带 ID 的请求数从 67/66 变为 68/68，结果是 `caught_up`。另看 `errors` 和 `trailing_errors`，分别表示可见范围的累计错误和末尾连续错误。后者归零时，仍应查看 `hook_failures`、`handoff_state` 和 `recovery`。没有证据的字段保留为空。记录本身不会触发恢复或建聊。

### 临时失败与升级恢复

0.11.2 起允许在 `offered` 和 `offered_stop` 阶段确认恢复。持久授权、当前轮次、模型和主会话工具事件仍须匹配。自动创建的接手首轮还要复查来源回执。恢复后如无新输入，沿用原移交登记和摘要，按自动流程调用一次 App 建聊。已预留、已发送或创建结果不明时不重发。

0.11.3 在派发前和接手前都校验 Git 状态。接手后只有 `dispatch --created` 登记已认领的同一目标时允许工作区继续变化，仍会复核文件摘要、预留记录与接手回执。`incoming_takeover=verified` 表示本轮已核实上游来源。`takeover=pending_confirmation` 表示下游已写回执但来源尚未确认目标。回执损坏或与目标冲突时显示 `receipt_mismatch`，应核对现有对话，切勿重发。

对短暂超时、连接断开、EOF 和明确 502/503/504 等故障，每轮前三次由去重后同轮、同模型的成功主请求恢复。自 0.8.3 起，超出三次仍保留 retry_budget 计数。持久自动交接启用时，真实成功后进入 awaiting_tool，再收到匹配的主会话 PostToolUse 事件才记为 success_then_tool，重新核对交接条件。没有主动重试或额外模型请求。旧版已锁定的失败、用户取消、明确额度、证书、鉴权、未知错误均不自动解除。无事件时无法代宿主继续。超过预警优先交接，默认第 68 次后还预留 10 次到第 78 次，按本机 220k 压缩线，180k 提醒保留约 40k 输入空间。供应商实际额度需另核。第二次跨会话后继续自动派发还需关联任务及本轮新证据。

升级前已启动、没有计数库或符合上文停滞条件的桌面首轮，可用 relay.py recover --host <桌面版程序> --transcript <当前记录> --repo <子目录> --id <编排> 只读检查。只适用于单次真实输入、已审阅、无错误路由、用户已开启当前持久范围、已有在途任务、进展及名额的会话。用 read_thread 核实当前要求和停止条件，确有未完工作、无其他写入且 due 为真才可追加一次 --offer。结果登记恢复轮次，已有计数保持不变，无库时只记已观察的路由，不写入 user_turn，不模拟 Hook，不增加授权。其后按 Skill 核验、移交和 dispatch。其他缺失事件、已结束会话或证据不足时只用旧链接核对。原链接可通过状态目录联接保留，实际 magpie-handoff 目录必须位于项目外，内部设置、计数与任务路径禁止重定向。

### 普通多阶段任务

在 bounded 模式下识别执行请求，自动记录会话、轮次、输入指纹和默认实施、验收阶段。原文仍由 App 保存。模型核对后用 mission.py begin --project <实际目录> --id <提示中的 work-ID> --session $env:CODEX_THREAD_ID --objective <目标> --requirements <脱敏需求> 一次建档并认领首项。按需提供 --tasks 细化计划。已有编排先核对，禁止重复创建。未关联时仅在有工具活动、有效请求且明确还有工作时最多复核一次。重复复核必须使用新验收证据。咨询和只读要求不自动纳入。模型仍负责判断任务、执行和验收。

## 自动创建桌面新对话

`user` 只识别继续消息。自动建聊有独立开关，默认关闭。在 App 项目根执行以下命令，按需选择一条设置。新设置替换旧范围，项目模式只绑定一个目录。

```powershell
$relay = "$HOME\.agents\skills\pirten-handoff\scripts\relay.py"
python -X utf8 -I -B $relay config --auto-handoff project
python -X utf8 -I -B $relay config --auto-handoff all
python -X utf8 -I -B $relay config --auto-handoff off
python -X utf8 -I -B $relay status
```

开启后，达到预警值且仍有工作时，桌面端模型按 Hook 指令保存进度并通过 App 创建同目录新对话。没有工具回调时，正常停止也有一次复核机会。已完成、暂停、需要用户决定或存在未结束的子代理时不建聊。插件依赖 Codex 运行 Hook 和模型实际调用工具。若供应商已拒绝请求，需从恢复链接续接。主动发送「取消 Pirten 自动交接」可排除当前来源会话。

`status` 中 `auto_handoff` 显示当前目录的持久范围，`authorization_mode` 明确当前有效的是 `persistent`、`one_time`、`disabled` 或 `none`，`one_time_authorized` 和 `one_time_consumed` 分别表示一次性授权是否仍待使用及是否已经消耗。`automatic` 只表示当前仍有一次性授权，不代表持久配置。`hook_requests` 为核对前计数库中的累计值，包含先前从日志补入的请求。`identified_hook_requests` 按请求 ID 和尝试序号单独统计可去重的 Hook 事件，不含无 ID 事件，旧库缺少去重表时省略。`route_gap` 为日志比计数库多出的请求数。差距持续增大时核对 Hooks 的加载、信任和运行状态。更换插件文件可能让正在运行的旧会话停止接收事件，更新后要用新加载的会话验证。

`handoff_state` 依次区分未触发、已提示（`offered` 或 `offered_stop`）、已独占登记（`reserved`）、已收到目标 ID（`created`）。后两者禁止重发。用 `target_thread` 检查新对话，用摘要对应的 `.claimed` 核实是否接手。登记只防止遵循流程的重复发送，不代表宿主已成功建聊。

运行中的会话可能仍引用启动时的插件版本。隔离验证发现，只改已审阅副本中的 `relay.py` 就能触发 `plugin contents changed; hook approval required`，影响提交、请求计数和停止事件。保留正在使用的安装副本，待相关任务结束后再安装新版本并审阅。不要向正在运行的插件目录同步开发文件。更新后分别核对原会话的事件增长和新会话的实际加载情况。

`status` 的 `verified_requests` 取可读取的路由条数和带 ID 的独立请求数中较大者。旧版累计偏大时，保留原值便于排查。如果本机桌面日志可读，`logged_hook_failures` 显示日志保留范围内本插件在本会话的失败次数，有失败时附最后的事件名和时间。缺少日志时省略。零失败仍需结合真实事件增长核实。

### App 接手首轮没有普通用户提交

桌面端通过 `create_thread` 启动的首轮可能没有 `UserPromptSubmit`。0.4.2 使用真实轮次核对先到的路由记录，预警时校验桌面交接事件、源会话的 `created` 登记、模型、目标、摘要校验值和接手回执。校验通过后只适用当前有效的持久设置，`user_turn` 保持为空。接手事件不触发继续短指令，不继承一次性授权。其他 App 创建的会话没有匹配回执时仍走手动提示。

旧版 0.4.1 运行期间可以用全局或项目中的 0.4.2 脚本检查真实接手首轮，无需替换运行中的插件。在 App 项目根执行以下只读命令。

```powershell
$relay = "$HOME\.agents\skills\pirten-handoff\scripts\relay.py"
python -X utf8 -I -B $relay delegated --transcript "<当前会话记录的绝对路径>"
```

仅在旧版已对该首轮发出提醒、独立计数或输入长度确实达到预警、用户明确启用当前范围且仍有工作时，按项目 Skill 核对后给同一命令加 `--offer`。它只登记这次符合条件的提醒，保留原计数，不发送消息。仍须通过 `status`、保存校验和 `dispatch` 独占登记后才可创建一次新对话。没有实际预警、已取消、已有后续输入或首轮已结束时不能使用。

## 旧会话的提交 Hook 失败

重新加载后显示 `trusted` 只能确认新加载的配置。若旧会话中的 `UserPromptSubmit` 报错且计数停滞，可以在**仍在运行的来源会话**核对当前提交。工具位于仓库的 `scripts/recover_submit.py`，与已安装的插件分开，更新它不会覆盖运行中的 Hook。

1. 先确认插件确实启用且当前版本的六项 Hook 均已审阅、可信。0.5.0 还需核对打包的任务脚本，安装副本必须与同版本源码匹配。用 App 的 `read_thread` 检查当前轮次原文、模型、目录、全部未处理消息与用户最新授权。已完成、已撤销、需要决定或有并发工作时停止。不得用此工具绕过插件停用或未信任状态。
2. 在 App 项目根执行 `python -X utf8 -I -B "<仓库>/scripts/recover_submit.py" --transcript "<当前会话记录的绝对路径>" --turn "<当前轮次 ID>" --model "<当前模型>"`。默认只读，依赖本机 Codex Desktop 的会话记录、事件日志和消息索引。记录缺失、格式变化或检查不通过时停止，不更改计数库。
3. 旧核查脚本的 --retry 已关闭，禁止重放用户输入。原宿主无法就地换版时，保留原始记录，先按本页的诊断和迁移步骤核对。


## 已经中断，只有旧会话链接

已安装独立 Skill 时，在同一项目的新对话里发送下方消息，并将占位文本替换为旧会话的实际链接。无需等 Hook 触发。

> 请用 $pirten-handoff 继续 codex://threads/旧会话ID 。先核对原始要求、最新决定、当前项目规则、已启用的 Skills 和实际改动，确认旧会话及子代理已停止写入，再从第一个未完成步骤继续。保留原授权边界，分别说明已验证和未验证的部分。

这条路径需要当前 App 能读取旧会话。只有交接文件时，使用保存时生成的提示词，先只读检查，再按需登记接手。

## 会话状态摘要

在原 App 根目录运行 `python -X utf8 -I -B <Skill目录>/scripts/mission.py brief --project <目标项目> --id <编排ID>`。只适用于新式主任务编排。当前会话由 CODEX_THREAD_ID 确定。命令只读一份指定编排，无须复制历史对话或全部验收日志。

| 当前情形 | 主会话应看到的 next_action | 后续操作 |
|---|---|---|
| 仍在分析 | continue_analysis | 按实际进展记录证据。仅分析可直接验收 lead，实施计划完成分析后再发布 |
| 主会话自办 | start_local 或 execute | 按编号开始或继续本项，完成后另做终验 |
| 计划可派发 | assign | 核对用户授权、剩余名额、下一项依赖和最新 revision |
| 已预留未绑定 | wait_for_binding | 查原目标。到期变为 inspect_delivery，防止重复创建 |
| 等待绑定时收到新要求 | lead_reconcile | 核对原话，复核成功撤销原派发 |
| 执行中或接力中 | wait_for_worker 或 wait_for_takeover | 跟踪 worker。旧会话交还后只读 |
| 执行轮次已结束，任务仍在执行中 | inspect_worker | 读取原会话，核实是否还有写入或交接 |
| 未完工作已交回 | inspect_return | 核对停写原因、已有进度和下一步，决定如何恢复 |
| 收到执行结果 | review | 查看 submitted_tasks，检查实际产物，接受或退回 |
| 已阻塞或只剩搁置分支及其下游 | inspect 或 inspect_deferred | 核对失败记录、作用范围和恢复条件 |
| 全部结果已接受 | verify | 主会话独立复验，逐项提交证据 |

后续界面先呈现当前负责人、等待原因、可用名额和应由谁执行下一步。通过 links 打开主会话或当前执行会话，展开 threads 可区分同一任务的各次接续。对已回传、已接受和已最终通过分别展示。来源变化、过期和失败优先显示需要复核的原因。后续即使做了操作按钮，也必须重新读取详细状态并使用原命令的授权和版本检查。只读摘要不包含原文、方案、证据正文、文件路径或绑定凭据，不能作为执行凭证。

## 主任务编排

单步任务可在当前对话直接处理。普通分阶段任务仍可使用 `begin`。需要持续记录分析、执行依赖或审查结果时，先核对已有编排。新编排由当前会话根据用户要求选择 `analyze --mode`。模式只约束任务流转，不能授予建聊权限。预警交接单独核验。

| 用户希望交付的结果 | 模式 | 执行与验收 |
|---|---|---|
| 只出分析、方案或审查结论 | `analysis-only` | 可跨会话继续分析。用 review 范围证据验收 lead，禁止发布实施计划 |
| 当前会话自行完成多个步骤 | `local` | 计划各项由主会话执行，一个名额即可。逐项提交，最后另做整体验收 |
| 明确要求分给独立会话 | `delegated` | 沿用旧版默认。各项须经独立执行、回传、主会话复核 |
| 有些步骤自办，有些交给独立会话 | `mixed` | 计划每项明确写 `executor` 为 `lead` 或 `worker`，遗漏时拒绝发布 |

| 阶段 | 允许推进的操作 | 下一阶段的条件 |
|---|---|---|
| analysis | 主会话 analyze 建档，逐行 reconcile，用 checkpoint 保存已查事实、决定、问题和下一步 | 仅分析交付用 complete。实施计划须覆盖全部要求和对应环境，满足依赖、轮次及预算后 publish |
| dispatch | 主会话从 ready_tasks 选择已就绪任务 | 自办项用 start-local。独立项用 assign 预留，等待执行方 bind |
| local | 主会话处理自办项，按本项编号 checkpoint、complete 或移交 | 成功后继续就绪项或终验。接续时一并接管主会话和当前项 |
| execution | 执行者只处理本项，可 checkpoint 及按原协议移交 | complete 提交独立证据，失败或未测进入 blocked |
| review | 主会话核实实际结果，用 review 接受或退回 | 接受后才能推进依赖。退回保留历史并使依赖该结果的后续验收失效 |
| blocked | 保留 failed、not_run 和停写状态 | 核实后可重排，确认只影响局部时可 defer |
| waiting | 只有搁置项及其下游，自动复核和交接等待 | 确认恢复条件后 requeue。不会自行重试或跳过 |
| final | 主会话按原始要求独立复验，必要时退回已审查的任务 | 主会话 complete 通过后才能交付。单独报告明确豁免 |

入口和参数见 [Skill 的主任务编排流程](plugins/pirten-handoff/skills/pirten-handoff/SKILL.md#主任务编排)。从 App 根调用同一版本的 mission.py。下例采用 mixed 模式。主会话可先查说明，也可先做导入校验。独立复核只依赖导入校验。

```json
[
  {"id":"implement","executor":"lead","title":"完成导入校验","requirements":[1],"acceptance":["[isolated] 逐项比对导入结果"]},
  {"id":"audit","executor":"worker","title":"复核错误提示","depends_on":["implement"],"requirements":[2],"acceptance":["[review] 核对错误行和字段定位"]},
  {"id":"guide","executor":"lead","title":"检查现有使用说明","requirements":[3],"acceptance":["[review] 核对文档中的输入格式"]}
]
```

每次以 `status --verbose` 为准。用 `coordination.sessions` 查主会话、执行会话、接续会话和本机跳转链接。主任务的 `coordination.revision` 绑定当前计划、进展和来源。桌面来源还需用 `source_review.revision` 复核原话。两者不能互换。执行方的 submitted 结果在主会话接受前不计入通过。终验必须另交逐条证据，不能复制执行结果。脚本能检查关联、覆盖和重复，事实仍须由主会话实际核验。

`next_task` 给出默认顺序。`ready_tasks` 只表示依赖满足，`waiting_on` 列出其余待执行项缺少的前置结果。执行者回传后默认先审查。核实已停写且不会改变待审依据时，可在 assign 或 start-local 加 `--defer-review` 先处理无关就绪项。待审结果仍须逐项审查，不能解锁下游。若导入校验被退回，复核结论随之失效，说明检查保留。

失败仍先阻塞整个编排。只有主会话确认执行已停、影响局限于本分支且允许继续，才能用 `defer` 搁置该项。也可搁置尚未开工的就绪项。依赖它的任务继续等待，失败记录仍可查，不能提前终验。全局叫停、需要用户决定或影响不明时保持停止或暂停。

首次分析、每次独立执行绑定、接续和异常接管消耗名额。自办项不额外扣费。delegated 在分析期至少留一个执行名额。发布后为待派发项、尚未开工的搁置项中的独立任务、未绑定预留和在途交接保留名额。失败后的重试在重排时重新检查尝试次数、名额和派发预算。未成功绑定的派发也计入派发次数。超过 15 分钟的预留须人工核对，禁止自动重发。

普通编排继续使用 schema 1。新主任务默认使用 schema 3。schema 2 按 delegated 处理，首次成功写入时升级为 schema 3。计划声明 watch 后使用 schema 4，后续接续继续使用同版控制器。只读查看不触发升级，无法识别的版本会被拒绝。

每次 assign 生成独立的派发编号。bind 同时核对原提示中的 `--assignment` 和一次性文件，旧提示不能用于新一轮返工。执行方回传后，若 Git 分支、提交或工作区状态改变，主会话需要复核并退回重验。Git 状态无法识别同一脏文件内的后续修改，无 Git 的项目也没有这层检查。主会话始终需要核对实际文件和验证结果。

App 实际创建对话需要明确授权和可用的宿主工具。执行结果写回本机编排，主会话在运行期间可用 wait_threads 等待并沿 worker 追踪交接。主会话退出后没有常驻调度器，不保证自动唤醒。核实旧会话结束后用原任务和 recover-lead 恢复。有在途登记时优先使用核验过的交接和 resume。脚本不会发送会话消息，不自动并发改同一项目。

### 恢复进度与调整任务

以下操作在 App 根目录下运行，使用插件分发目录中的 `scripts/mission.py`，都附带 `--project <目标项目> --id <编排ID>`。写入时还要指定 `--session $env:CODEX_THREAD_ID`。涉及修订号的操作每次都从新读取的 `status --verbose` 取 `coordination.revision`，输入文件放在项目外。

阶段有新证据时，可在 checkpoint 附 `--decision <决定和理由>`。接手后先用 `context --task lead` 或 `context --task <当前执行项>` 核对要求、限制、待复核输入和预算。records 中的 milestones 按发生顺序保留决定和进展，next_step 只取当前尝试。主会话可以查全局，执行者的详细任务记录仅含主任务、本项及上游。仍须按来源定位复查原话、授权和最新产物。

`coordination.schedule` 对就绪任务按下游最长路径、能立即解锁的任务数排序，同分保持计划顺序。它提供建议，默认 next_task 仍保留原顺序。需要改变已有依赖时使用 replan。任务粒度发生变化时，使用 `reshape --spec <文件> --reason <调整依据> --revision <当前值>`，例如把原有两个验收条件拆开。

```json
{
  "replace": ["audit"],
  "parts": [
    {"id":"fields","title":"核对字段","items":[["audit",1]],"requirements":[1],"executor":"worker"},
    {"id":"rows","title":"核对行号","items":[["audit",2]],"requirements":[2],"executor":"worker"}
  ]
}
```

合并时把原编号都放入 replace，在一个新项的 items 中逐条引用原验收序号。只能替换互不依赖、尚未执行且没有历史的非重复任务。全部原验收条件各引用一次，保留需求覆盖。各新项继承原有前置、风险、技能和 watch 的并集，原下游等待所有新项。重复编号、循环依赖、漏项或预算不足均不会写入。

### 并行只读审查

默认串行。仅在用户授权并行和独立派发、执行环境能保证只读时启用。每个参与项须由 worker 执行，所有验收条件带 `[review]`，并声明 watch。例如两人分别核对同一份导出文件的字段和行号。

1. 在计划对应项加入 `"watch":["output/report.csv"]`。从第一项开始，每次 `assign` 附 `--parallel-read`，使用各自独立的预留文件。等待上一项完成 bind，核实其仍在只读执行，再预留下一个独立就绪项。预留、移交或阻塞期间不扩大并行范围。
2. 主会话用 `brief --wait 30` 查看 readers、各项 turn、提交结果 results 和 blocked_tasks。inspect_worker 指出需核实的执行者。inspect_delivery 表示需要检查派发，确认未绑定才可撤销预留。持有者使用自己的任务编号，执行中禁止写项目、启动自办项或调整计划。
3. 有人失败或交回时，主会话核对 drain_readers，逐个确认其他人停写并 release，未绑定项按原凭据和状态核对后 requeue。已登记的移交仍凭原回执 resume，此时只交回，不提交通过。全部退出后逐项处理 blocked_tasks，禁止用一次重排解除其他阻塞。

watch 每项支持 1 至 128 个项目内普通文件，使用斜线分隔的相对路径，不允许重复或重定向。并行只读项在派发时即须有这些文件。普通任务也可用 watch，最迟在成功提交时提供文件。系统记录 SHA256，在回传审查、启动直接下游和最终验收时复核。发现变化时核实原因并退回受影响分支。文件指纹不能阻止外部进程写入，也不能发现未列入 watch 且未反映在 Git 状态中的改动。

### 批量审查和返工

主会话在 review 阶段用 `review-batch --verdicts <文件> --revision <当前值>` 汇总独立复核结果。示例文件如下。

```json
[
  {"task":"fields","decision":"accept","reason":"重新读取导出表头，六列均与约定一致"},
  {"task":"rows","decision":"return","reason":"缺少空行之后的错误行号核验"}
]
```

仅处理已回传的项。决定过期、理由重复、文件变化或预算不足时，整批保留原状态。必须实际复核交付内容。旧检查点、执行结论、返工前的证据和审查理由不能直接用作主会话终验。

在 mixed 计划中，如果独立名额或派发次数耗尽且授权允许自办，在 `review --decision return`、含退回决定的 `review-batch` 或 `requeue` 上加 `--changes <文件>`。例如 `[{"task":"rows","executor":"lead"}]`。按调整后的依赖和预算一次写入，保留尝试和旧结果。并行收回期间仅可把本次重排项改为自办，所有持有者退出且阻塞解决前不能启动。派发次数不返还，禁止借改派重置尝试或扩大权限。

### 等待与收回未完工作

在原 App 根目录用同版 `mission.py`，各命令附 `--project <目标项目> --id <编排ID>`。写入时另附 `--session $env:CODEX_THREAD_ID` 和刚复核的 `--revision <coordination.revision>`。

- 主会话用 `brief --wait 30` 等待一次变化，最多 120 秒。默认不等待。只在等待绑定、执行或移交时读取本机记录。返回的 `wait_reason` 为 `changed`、`timeout` 或 `not_waiting`，分别表示观察到变化、等待到期或当前无需等待。有待复核输入时直接返回。按最新角色和 `next_action` 决定下一步，超时不会重发、回收或增加预算。
- 已绑定且没有在途移交时，`worker_turn` 显示本机桌面最新轮次的状态。看到 `inspect_worker` 时先核对原会话、子代理、实际文件和未提交成果。轮次结束无法证明任务完成。无记录或暂时不可读时该字段为 null 或 unknown，不能据此收回。
- 执行者遇到跨分支变更或需要重新规划时，先保存可核实进展、停止项目写入，运行 `release --task <编号> --reason <停写依据> --next-step <恢复建议>`。自办项也可交回。独立执行者只能追加自己这项的验收条件，不能改兄弟任务或新增分支。
- 执行方异常结束且没有主动交回时，主会话确认停写后可在上述命令追加 `--previous-session <当前执行会话ID> --force`。命令会重新查验最新轮次。仍在执行、历史缺失、持有者不符、已暂停或已登记在途移交时均拒绝。已有在途移交仍按回执接续。
- 交回后先进入 blocked。用 `status --verbose` 查看本项的 `result.summary`、`result.interruption.next_step`、`checkpoints` 和 `source_review`。交回不产生验收证据，也不解锁下游。恢复条件已核实可用 `requeue`，它保留历史并检查原尝试次数、名额和派发次数。若需先改计划且确认仅影响本分支，先 `defer`，再用 `reconcile` 或 `replan` 调整，最后显式恢复。全局阻塞时继续停写。

例如 mixed 计划中的执行会话用完了最后一个名额，此时用户追加一项前置检查。执行方可主动交回。主会话在核实授权和影响范围后，搁置原项，随新输入增加自办检查，并将原项改为依赖该检查的自办项。原尝试记录保留，检查通过后才能继续，最后仍须独立复验。

### 调整已发布的计划

假设上例中的 audit 尚未派发，用户允许主会话自行审查，并要求同时检查使用说明。主会话先核实原始要求、权限和停写状态。若没有新输入待复核，在项目外保存以下 JSON 数组，然后用 `replan --changes <文件> --reason <核实依据> --revision <coordination.revision>`，附原项目、编排 ID 和当前会话 ID。

```json
[{"task":"audit","executor":"lead","depends_on":["implement","guide"]}]
```

- 只改需要调整的字段。depends_on 替换完整依赖列表，使用展开后的编号。清空依赖须明确写空数组，不能删除上一轮的必需依赖。混合计划可改执行者，固定模式保持原执行方式。调整不会派发或启动任务。
- 只可改 pending 和 deferred。搁置项保留证据和状态，恢复仍须 requeue。预留、执行中、移交中、暂停或全局阻塞时禁止调整。批量操作按整批最终名额、派发预算和依赖图验证，失败时原计划不变。完成后重新读取 status --verbose 和最新 revision。
- 有新增输入时，先核对原话。在 reconcile 复核文件顶层用 changes 放同一数组，随来源、append 和 new_tasks 一起保存。新增项 after 可以是一个前置编号、多个前置编号的非空数组，或表示独立任务的 null。只有全部前置都通过才能开工。已搁置项可补充验收条件，仍须显式恢复。
- 原要求改变已回传或已验收的结论时，在对应 append 项写明 reopen 依据。系统按变更前的依赖合并所有返工范围，每项只归档一次，再应用新依赖和执行者。不能用调整删除验收条件、跳过历史尝试或扩大派发授权。

## 持续任务与多会话编排

在准备持续处理的项目里，可以直接对启用了本 Skill 的 Codex 说“用 $pirten-handoff 记下这些需求，按依赖拆分，串行审查五轮。每轮都要有测试证据，遇到授权问题就暂停”。模型负责规划、执行和核对证据。`mission.py` 保存任务和进度、选择可执行项并检查接手资格。脚本不会自行建聊、发送消息或在会话结束后继续运行。创建新会话需要已有授权和可用的 App 工具。

### 在空目录试跑

在本仓库根目录的 Codex PowerShell 7 终端依次运行以下三段。示例使用同一个会话，演示直接认领和预留后绑定。目标是核实临时项目保持为空。示例不需要依赖文件，也不会打开链接。实际使用时把 `$project` 换成目标项目的绝对路径，按脱敏后的原始要求填写 `--requirements` 或传入已有的 UTF-8 文件 `--requirements-file`。

```powershell
if (-not $env:CODEX_THREAD_ID) { throw '请在 Codex 会话中执行，不要伪造会话 ID' }
$mission = (Resolve-Path -LiteralPath '.\scripts\mission.py').Path
$run = Join-Path ([IO.Path]::GetTempPath()) ("mission-" + [guid]::NewGuid().ToString('N'))
$project = (New-Item -ItemType Directory -Path (Join-Path $run '空项目')).FullName
$common = @('--project', $project, '--id', 'audit-demo')
python -X utf8 -I -B $mission init @common --objective '验证两轮检查' `
  --requirements '连续检查两次，项目内不能出现状态文件' --skill local-dev-flow `
  --rounds 2 --max-sessions 3 --stop-condition '证据不足或需要用户决定时暂停'
python -X utf8 -I -B $mission draft @common
```

`draft` 返回给规划会话的提示。核对规划会话生成的 JSON 数组后再交给 `plan`。这里直接使用两轮计划。`next` 只预览任务，`claim` 成功才开始工作。

```powershell
$plan = Join-Path $run 'plan.json'
'[{"id":"check","title":"检查目录","acceptance":["目录为空"],"repeat":2}]' |
  Set-Content -LiteralPath $plan -Encoding utf8
python -X utf8 -I -B $mission plan @common --tasks $plan
$next = python -X utf8 -I -B $mission next @common | ConvertFrom-Json
if ($LASTEXITCODE -or $next.task.id -ne 'check@r1') { throw '请核对计划' }
$owner = @('--task', $next.task.id, '--session', $env:CODEX_THREAD_ID)
python -X utf8 -I -B $mission claim @common @owner
if ($LASTEXITCODE) { throw '认领失败，请核对状态' }
function Complete-EmptyDirectoryCheck {
    $count = @(Get-ChildItem -LiteralPath $project -Force -ErrorAction Stop).Count
    $result = if ($count -eq 0) { 'passed' } else { 'failed' }
    $proof = Join-Path $run ($owner[1] + '.json')
    ConvertTo-Json -Compress -AsArray -InputObject @{
        kind = 'check'; value = "目录条目数为 $count"; status = $result
    } | Set-Content -LiteralPath $proof -Encoding utf8 -ErrorAction Stop
    $done = python -X utf8 -I -B $mission complete @common @owner `
      --summary "检查目录，结果为 $result" --evidence-file $proof | ConvertFrom-Json
    if ($LASTEXITCODE -or $done.task.status -ne 'completed') { throw '停止并复核证据' }
    $done.mission_status
}
Complete-EmptyDirectoryCheck
```

第二轮演示预留。真实跨会话时，在 `reserve` 成功后把返回的 `prompt` 交给获准的目标会话，或由用户打开 `link` 核对后发送。绑定命令只在接手会话执行一次。下面在原会话执行相同的绑定流程，不能再用该链接重复接手。

```powershell
$ticket = Join-Path $run ([guid]::NewGuid().ToString('N') + '.txt')
[guid]::NewGuid().ToString('N') | Set-Content -LiteralPath $ticket -Encoding utf8
$offer = python -X utf8 -I -B $mission reserve @common --token-file $ticket --link | ConvertFrom-Json
if ($LASTEXITCODE -or $offer.task.id -ne 'check@r2') { throw '预留失败，请核对状态' }
$owner = @('--task', $offer.task.id, '--session', $env:CODEX_THREAD_ID)
python -X utf8 -I -B $mission bind @common @owner --token-file $ticket
if ($LASTEXITCODE) { throw '绑定失败，请勿继续' }
Remove-Item -LiteralPath $ticket
Complete-EmptyDirectoryCheck
python -X utf8 -I -B $mission status @common --verbose
```

预期为 `status=completed`、`tasks.completed=2`、`tasks.active=0` 和 `session_count=2`。`status` 返回状态文件位置。示例的计划和空项目位于 `$run`，状态文件单独保存在项目外。试跑后只清理本次生成且不再需要的临时材料。

### 规划、派发与中断恢复

- `status` 的 `dispatch.next_task` 给出下一项建议，不能派发时查看 `dispatch.reason`。同一编排只允许一个预留或执行中的任务，即使其他任务没有依赖也会显示 `busy`。其他编排和会话的写入需另外核对。`--verbose` 包含需求、约束、任务结果与最近 20 个事件，只在本机核对。
- `--rounds` 限制每项任务的 `repeat`，默认 1。五轮审查可以使用 `--rounds 5` 和 `"repeat":5`。如需最终复核等待第五轮，写 `"depends_on":["check@r5"]`。不写轮次时匹配同轮，最多到上游的最后一轮。计划还可指定 `risk` 和 `skills`。
- `--max-sessions` 默认 10，计算成功的 `claim` 和 `bind` 次数，同一个会话再接一项也占一次。预留暂占名额，重排或重新入队不返还已经使用的次数。五轮加一次终验至少需要 6 次，另为中断恢复留出余量。预算耗尽时拒绝新派发，不会自动增加预算。
- 每次预留在项目外单独生成一个仅本机可读的 UTF-8 文件，两端使用同一个 `--token-file`。核对文件来源，绑定成功或确认过期后清理。兼容 `--token` 模式时，目标会话需另行取得原值并通过 `$env:MISSION_TOKEN` 提供。不要分享凭据、原始状态文件或包含 `reservation` 的输出。链接仅预填，可能打开多个窗口，只有一次绑定能成功。
- 异常退出先看 `status --verbose` 和实际会话。预留超过 15 分钟后在后续状态检查时回收。执行中断要确认旧会话停止写入，再由原会话用 `requeue --task <ID> --session $env:CODEX_THREAD_ID --reason <原因>` 重新入队。执行中或阻塞的任务会在 `history` 保留本次结果、已有证据和重新入队原因。其他会话接管执行中任务或达到 `--max-attempts`（默认 2）时需要人工复核和 `--force`，禁止盲目重试。
- `complete` 只接受非空证据数组，每项都需要 `kind`、`value` 和 `status`。`failed` 或 `not_run` 导致 `blocked`。修正原因并复核后用 `requeue` 恢复，不能直接切到 `active`。`transition --status paused` 暂停，`transition --status active` 恢复暂停，`stopped` 和 `completed` 是终态。自定义停止条件由执行会话核对，脚本不判断自然语言证据是否属实。
- 状态按目标项目绝对路径隔离，存放在 `magpie-handoff/missions/`。根目录优先采用环境变量 `AGENT_SKILL_STATE_DIR`，再读取配置文件的 `[shell_environment_policy.set]`，未设置时回退到 `CODEX_HOME` 或 `~/.codex`。所有接手会话需使用同一状态根和项目路径。计划文件、`draft --output` 和证据文件由调用方指定，建议保存在项目外。

### 执行到一半需要换会话

`reserve` 和 `bind` 用于尚未开始的任务。已经执行中的任务使用 `handoff` 和 `resume`，保留原任务、轮次及尝试次数。先核对当前使用的 `pirten-handoff` 目录确实包含 `scripts/mission.py`。本机可能同时存在用户级 Skill 与 `pirten-handoff:pirten-handoff`，不能仅凭显示名判断版本。

1. 旧会话在可恢复的停点，从 **App 项目根目录** 运行 `handoff`。以下示例沿用上面的脚本、项目与编排变量，`$task` 填实际执行中的任务 ID。登记后旧会话停止项目写入，不能再提交完成结果。`dispatch.reason` 会显示 `handoff_pending`。

```powershell
$pending = python -X utf8 -I -B $mission handoff @common --task $task --session $env:CODEX_THREAD_ID | ConvertFrom-Json
if ($LASTEXITCODE) { throw '移交登记失败，请核对当前任务和剩余次数' }
$pending.marker
$pending.skill
```

2. 在“下一步”注明原任务、Skill 位置和 resume 要求。已关联的 Stop 模板、已获自动提示的 relay.py save --require-context 会读取本轮在途登记，将原标记写入摘要后才计算校验值。若已写入的标记仅有编排名误抄而任务和随机码一致，保存时改用登记值。存在多条标记、任务或随机码冲突则拒绝。独立保存须自行附原标记。目标是子仓库时，独立或自动保存使用 relay.py save --repo <相对目录>。手动模板由 Stop 保存，文件只覆盖 App 根时，接续命令还会核对移交登记里的子目录和 Git 状态。不要为同一任务额外预留或重复建聊。

手动入口使用 $pirten-handoff resume --ref <来源会话ID>/<交接ID>。在原项目根执行 relay.py check --ref <原引用>，链接中有 --sha256 时一并传入。只解析该项目状态目录的指定文件，返回绝对路径供 resume 使用。旧绝对路径仍支持 --file。旧 Stop 摘要误抄 work 编号时，按 Skill 的中断恢复规则复核本人本轮输入、旧轮次、完整登记和原文件，再使用 --reviewed-marker。不能修改旧文件或直接改写任务登记。
3. 新会话先核对现行规则、原始授权、脚本路径、工作区及旧会话停止写入的证据。在 App 根目录对指定文件执行只读 `relay.py check`，通过后用 `check --claim` 登记。将只读校验返回的 `sha256` 赋给 `$sha`，`$note` 为指定文件的绝对路径。重新设置 `$mission`、`$common` 和 `$task`，在 App 根目录执行下列命令。

```powershell
python -X utf8 -I -B $mission resume @common --task $task --session $env:CODEX_THREAD_ID `
  --file $note --sha256 $sha
if ($LASTEXITCODE) { throw '接续失败，保留现场并停止项目写入' }
```

接续会再次只读校验文件、回执、旧会话、目标目录和移交标记。成功后只扣一次接手名额，不增加失败次数。Git 指纹只包含分支、提交和状态，需要另行核对文件内容。旧会话意外中断、未登记移交或标记未写入时，先按上方中断恢复流程核实，不能自动使用 `--force`。任务记录和回执都不会授予建聊、发布或其他外部操作权限。

## Skill 的位置与安装

仓库同时包含 Codex 插件和独立的 `pirten-handoff` Skill。只需要通过链接或摘要接手时，可单独使用 Skill。需要请求计数和阈值预警时，请安装插件并审阅 Hook。

单独安装时，在仓库根目录运行以下 PowerShell 命令，把用户 Skill 目录联接到当前源码。若已有联接，请先核对它指向的源目录。请让全局入口指向本仓库 plugins/pirten-handoff/skills/pirten-handoff。旧工作目录与根目录 skills 可用目录联接兼容，不再维护平行副本。仓库脚本 scripts/mission.py 直接加载打包的实现。

```powershell
$skillSource = (Resolve-Path -LiteralPath './plugins/pirten-handoff/skills/pirten-handoff').Path
$skillRoot = Join-Path $env:USERPROFILE '.agents\skills'
New-Item -ItemType Directory -Path $skillRoot -Force | Out-Null
$target = Join-Path $skillRoot 'pirten-handoff'
if (Test-Path -LiteralPath $target) {
    throw "目标已存在，请先核对来源：$target"
}
New-Item -ItemType Junction -Path $target -Target $skillSource | Out-Null
```

用 `skill-creator` 校验独立 Skill 时，在同一 PowerShell 会话中执行下列命令。

```powershell
python -X utf8 -B "$HOME/.codex/skills/.system/skill-creator/scripts/quick_validate.py" $skillSource
```

## 初装与离线验收

1. 确认 App 能调用 `python.exe`，需要 Python 3.9 或更新版本，仅使用标准库。本机测试时 Codex 自带程序版本为 `0.180.0-alpha.5.1`，Hooks 功能已开启。
2. 先运行上方离线检查，确认通过后在仓库根目录运行下方安装命令。已有相同版本的插件时，直接核对安装状态。
3. 在 App 的 **Settings → Hooks** 或输入框的 **Review hooks** 中，逐项审阅本插件的六个 Hook 和执行脚本。确认与本地源码一致后再信任。更新脚本后可能需要重新审阅。不要同时为桌面端启用其他脚本中的自动交接逻辑。
4. 按上方命令查询 `status --host`，核对版本、来源、启用和信任状态。不要为测试新建对话或发送控制口令。
5. 查看离线结果。`test_manual_roundtrip_and_no_overwrite` 回放提交与停止事件，检查摘要、进度及防覆盖。`test_new_chat_link_and_read_only_resume` 在本地解析链接和核对接手，不发送预填文本。后续真实工作如需交接，按 Skill 核实授权、目录、模型和未完任务。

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

如果插件列表没有刷新，待运行中的任务结束后重启 App，再到 Hooks 页面审阅。不要直接修改信任记录。同一版本更新插件内容也可能使六项 Hook 全部需要重新审阅。更新时先核对源码、测试和待安装文件，再集中同步一次，通过桌面端或 CLI 的 `/hooks` 逐项核实命令、来源及脚本。更新后检查六项都已启用且为 `trusted`。只在状态目录切换继续模式，无需改动插件内容。

## 真实任务中可单独发送的三条控制消息

| 完整消息 | 效果 |
| --- | --- |
| `立即生成 Pirten 交接` | 跳过阈值，提示模型按五项必填格式生成手动交接，应附“阶段进展”和“近期关键操作”两行，可附“已启用 Skills”行，并清除待用的自动授权 |
| `允许 Pirten 在本会话自动新建对话并发送一次交接摘要` | 试验功能。达到阈值后提示模型先核实授权，再尝试使用 App 的 `create_thread` 创建一次同项目、同目录、同模型的本地新对话并发送摘要 |
| `取消 Pirten 自动交接` | 撤销尚未使用的自动授权，不会撤回已发送的内容 |

表格中的一次性登记在发出提示时消耗，不继承到下一会话。持久范围单独生效。若创建结果不明，请先检查侧边栏，避免两边同时修改同一份文件。

如果在同一条消息里既说明任务又明确授权，可点名 `$pirten-handoff` 让助手核对当前用户原话并登记一次。Hook 只自动识别表格中的完整消息。登记时检查本会话最近一轮及模型，触发时仍需核对原文、撤销情况和未完成工作。已开启项目或全局自动交接时，无需再登记一次性授权。自动交接发送经过核验的交接提示，不会自动发送“继续”，也不会按每轮随机 1–3 次发送消息。

## 继续提醒开关

Hook 不能替供应商发送一条用户消息，也不能绕过供应商的会话上限。它可以在收到真实用户消息时追加上下文，或在模型正常停止后显示提醒。默认是 `off`。可在项目根目录用以下命令设置持久模式，配置写入状态目录的 `magpie-handoff/settings.json`。

```powershell
$relay = "$HOME/.agents/skills/pirten-handoff/scripts/relay.py"
python -X utf8 -I -B $relay config --continue-mode off     # 关闭
python -X utf8 -I -B $relay config --continue-mode user    # 用户发送“请继续”时追加指令
python -X utf8 -I -B $relay config --continue-mode normal  # 正常结束后提醒用户发送“请继续”
python -X utf8 -I -B $relay config --continue-mode both    # 同时启用
```

`user` 模式支持完整的“继续”“请继续下去”“请进行深度思考后继续下一步”“请完美的继续下去”等短指令，前后可附一个 `codex://threads/<旧会话ID>` 链接。附链接时提醒模型用 `read_thread` 核对旧进度。提问、引用或含其他限制的长消息由模型按原文理解，避免误加继续指令。匹配后 Hook 返回一条提示和模型上下文，不会再发送用户消息。提示的显示位置取决于宿主。

### 多次过程提醒与停止复核

0.5.0 支持指定多个提醒时点。过程提示默认关闭，`--continue-during all` 覆盖本机所有受支持的目录，`project` 只绑定当前目录，`off` 关闭当前生效的设置。旧版单目录设置仍然有效。这个开关与短指令识别、停止复核、自动交接相互独立。只写配置不会升级正在运行的旧版 Hook。

在 App 根目录运行以下示例可为所有受支持目录开启三次过程提醒和每轮最多三次复核。保留已有的自动交接范围。需要自动建聊时按上文单独设置。

```powershell
python -X utf8 -I -B $relay config --continue-mode both --continue-on-stop bounded --stop-limit 3 --continue-during all --during-requests 28 48 68
python -X utf8 -I -B $relay status
```

提醒时点须为 1 至 5 个严格递增的正整数。未设置时沿用第 28 次。计数取路由总数和带 ID 的主会话请求数中较大者。每个时点仅触发一次，跨轮不重置。仅在计数恰好匹配且有符合条件的 `PostToolUse` 时追加上下文。错过不补发。计划模式、本轮取消或失败、活跃子代理、已到交接预警时跳过。接手首轮还需核对来源和回执。

用 `relay.py status` 查看 `during_requests`、`during_sent`、`last_during_request`、`mission`、`stop_passes`、`stop_limit` 和 `stop_reason`。触发记录仅表示 Hook 生成了提示，不能替代服务端要求的真人交互。自动复核会增加模型请求。脚本不会后台常驻或在用户退出后重启会话。

| 模式 | 正常停止后 |
|---|---|
| `off`（默认） | 不自动复核 |
| `once` | 明确的继续短指令最多复核一次 |
| `bounded` | 明确继续短指令或已识别的普通执行任务，未关联编排时最多复核一次。普通任务还要有工具活动、主请求和明确未完的工作。已关联任务每次都需要新证据。每轮上限可设 1 至 5，默认 3 |

在 App 根执行编排命令，子仓库用 `--project` 指定。启用 `normal` 或 `both` 配合 `bounded` 后，`claim`、`bind`、`resume`、`checkpoint` 和 `complete` 会核对当前会话的计数库。返回 `follow=linked` 表示本轮已关联。关联失败不会回滚已完成的任务操作，不要盲目重试。多个编排争用同一轮时停止自动复核。

长任务出现已验证的中间成果后，可按下例登记。沿用编排示例中的变量，`$evidence` 指向本次真实证据的 UTF-8 JSON 文件。全部验收完成后仍须用 `complete`。每次提交后主动核对下一项，不必等到停止事件。

```powershell
python -X utf8 -I -B $mission checkpoint @common --task $task --session $env:CODEX_THREAD_ID --next-step '核对剩余验收项' --evidence-file $evidence
python -X utf8 -I -B $mission status @common --verbose
```

重复证据不能推进同一任务。失败或未测会阻塞编排。复核按最新进度消费一次，进入下一次复核还需新的主会话请求。只有本会话持有的活动任务，或本会话验收后仍有可派发项，才会继续。最后一个接手名额可用于完成已认领的任务，不能再派发或移交。需要决定时执行 `transition --status paused`。任务完成、暂停、失去所有权、无新进展或达到限制时停止。自然语言停止条件和证据真实性仍由执行者核对。

到达交接预警时优先核对自动交接范围。已关联的在途任务必须先登记 `handoff`，并把标记写在摘要“下一步”，按目标使用 `--repo`。发送登记会复核目录、标记及剩余名额。接手后仍须 `check --claim` 和 `resume`。下一项尚未认领时，先核实认领和移交各自所需的名额。

### 切回一次复核或关闭

默认关闭。仅在 `normal` 或 `both` 模式下，另行开启 `continue_on_stop` 且本轮由明确的继续短指令启动，才会在正常停止时请求 Codex 再检查一次。通过 [Codex Stop Hook](https://learn.chatgpt.com/docs/hooks) 的 `decision: block` 在同一轮追加自动提示，不创建新会话。这会增加模型请求，不代表真人互动或新授权。计划模式、已报告失败或取消、本轮已复核、仍有活跃子代理、达到交接阈值时均不追加。普通提问不触发。`user` 和 `off` 始终不追加。

```powershell
python -X utf8 -I -B $relay config --continue-mode both --continue-on-stop once
python -X utf8 -I -B $relay config --continue-mode user --continue-on-stop off
```

将来面板可分别编辑 `continue_mode` 和 `continue_on_stop`。同一份设置可选填 `thresholds`，按已支持的两条路由分别设置预警值。例如 `{"continue_mode":"user","thresholds":{"pirten":{"requests":78},"pirten-fix":{"requests":78,"tokens":180000}}}`。未指定的值沿用默认，环境变量 `PIRTEN_HANDOFF_REQUESTS` 和 `PIRTEN_HANDOFF_TOKENS` 优先。计数仍按会话合并，切换路由不重置。

### 上限中断后的恢复

在原 App 项目根目录查询同项目已登记的旧会话。命令只读，不发送消息。已达到预警值或有明确的上限错误时，返回的 `recovery_link` 会预填读取旧会话的提示，无需旧会话再发起模型请求。

```powershell
python -X utf8 -I -B $relay status --thread "<旧会话ID>"
```

若失败事件包含供应商的 100 次上限提示，Hook 会尝试直接返回恢复链接。上限附近的 HTTP 400 也会提供恢复提示，只有明确的上限错误才标为 `hard_stop`。旧的临时错误不会单独触发上限判断。App 未派发失败事件时可用上方命令回读路由日志。新对话必须重新读取旧会话并核对实际进度，不能假设被拒绝的最后一条回复已经完成。

### 为什么提示数和 API 数不一样

“约 78 次”表示触发提醒时的本地估计。Hook 在用户提交、工具完成、停止和只读查询时核对同会话路由日志。同一轮内先从日志补入的请求会抵扣后到的 Hook 事件，再取两边累计值的较大值。下一轮保留上一轮已核对的总数。旧版已累计的偏差不会被自动改写。`route_requests` 表示可核对的路由条数，`successful_requests` 要求本地和已记录的上游响应均为 200，`errors` 为其余记录。`upstream_200` 单列当前日志明确记录的上游 200 条数，例如本地 499、上游 200 会同时计入本地错误和上游 200。日志缺失、截断或延迟会使这些数与 Hook 计数不同，均不能代替供应商账单。

## 交接保存位置与状态查询

手动、独立和自动交接共用 `<状态目录>/magpie-handoff/projects/<项目名-路径摘要>/<会话 ID>/`。保存的文件有 `*.md`、`*.claimed` 和启用 Hook 后的 `counts.db`。项目名相同时用路径摘要区分。按以下顺序选择状态目录。

1. 如果已为 `local-dev-flow` 设置 `AGENT_SKILL_STATE_DIR`，复用该绝对路径。配置的目录不可用时报告失败，不往项目根目录写入。
2. 若进程未继承该变量，脚本会读取 `CODEX_HOME/config.toml` 的 `[shell_environment_policy.set]` 中的 `AGENT_SKILL_STATE_DIR`。仍未配置时使用 `CODEX_HOME`，其默认值为 `~/.codex`。Windows 上也能将默认位置的 `magpie-handoff/projects` 设为指向现有状态目录中同名子目录的目录联接。

升级时保留原路径。存在旧版 `$PLUGIN_DATA/<会话 ID>/counts.db` 且新位置没有计数库的会话会继续使用旧库，以免拆分计数或丢失撤销记录。新摘要按新规则归类。不要移动仍在使用的数据库，或分开移动摘要和接手记录。插件不会自动清除旧文件。

从 App 项目根运行下列只读命令，核对本会话的实际路径、请求数、最近输入长度、子代理、授权状态、当前目录的摘要数、最近修改时间及接手记录。时间来自文件系统，接手时仍要指定文件并执行 `check`。

```powershell
python -X utf8 -I -B "$HOME/.agents/skills/pirten-handoff/scripts/relay.py" status
```

长任务可以用 `save` 单独保存阶段摘要，交接摘要必须包含“阶段进展”和“近期关键操作”两行，阶段性保存可继续使用独立的宽松摘要。只保留必要结果，避免复制完整工具日志。阶段保存不会创建新会话，也不会消耗自动授权。

## 适用范围与限制

- 检查会话记录中的桌面来源、主会话、工作目录、Magpie 供应商和事件中的模型前缀。同时核实本机 Magpie 配置中的 Responses 地址，别名改指其他站点时跳过。使用其他模型时不会注入提示或存储计数。共享 Codex 配置的 CLI 及其他模型仍可能有运行 Python 做筛选的开销。无需改动 AGENTS.md、Magpie、Claude Code 或其他交接脚本。
- `PostModelRequest` 按每次请求尝试计数。相同请求 ID 和尝试序号只计一次，不同重试分别计算。缺少请求 ID 时仍计数，无法去重。每次核对时从本机 Magpie 的 `~/.config/magpie/usage.jsonl` 末尾最多读取 16 MiB，筛选同会话、指定别名、主机名为 `api.pirten.com` 或 `free.pirten.com` 且路径为 `/v1/responses` 的记录。
- 子代理与主线程可共享会话 ID。`SubagentStart` 和 `SubagentStop` 记录开始与停止，插件把可识别的子代理请求纳入总数并单独列出。输入长度只看主线程最近的 `input_tokens`，补计时从主线程记录末尾最多读取 1 MiB。不会把共享日志最后一行当作主线程输入。缺少线程标识、记录或模型前缀时，子代理可能漏计。一次汇总答复可能涉及多次请求，插件无法确认供应商的额度算法。
- 当提醒触发且仍有子代理未报告停止时，本次只给手动入口，消耗已登记的一次授权。先核实写入状态，再让新对话接手。新会话按自己的项目目录核对持久设置，不继承一次性授权。
- `PostToolUse` 和 `UserPromptSubmit` 可向模型追加交接提示。同一轮最多提示一次。若最后一次请求才越线且之后没有工具调用，启用持久自动交接并符合条件时，`Stop` 会要求模型复核一次是否还有未完成的工作。手动模式只提醒。大段输出、网络失败和服务器提前拒绝均可能导致来不及交接，插件无法硬性拦截请求或在 HTTP 400 后恢复未写入的进度。
- 手动模式依赖模型在最后答复中生成约定标题、五项完整摘要、阶段进展、近期关键操作和适用的可选字段。`Stop` 只写入符合格式且正文不超过 12,000 字符的摘要。每轮独立保存，已有文件不覆盖。项目根目录的 `HANDOFF.md` 保持原样。自动模式要求模型先调用 `relay.py save` 保存，用 `check` 校验后再发送带文件路径和 SHA256 的提示词。读写接手前用 `check --claim` 登记，只读验收不登记。
- 摘要为本地明文，可能包含项目细节。请使用仅本人可访问的状态目录。链接含本地路径，分享前请检查。脚本不自行联网，发送给模型的内容仍会通过当前供应商处理。
- 可在插件列表中停用或卸载。使用命令行卸载时，沿用上面的 `$codexExe`，运行 `& $codexExe plugin remove 'pirten-handoff@handoff-local'`。确认市场没有其他插件在用后，可运行 `& $codexExe plugin marketplace remove handoff-local`。卸载前保留所需摘要，勿删除其他插件数据。

## 已验证的范围

0.6.0 在正式环境中完成了一次同项目、同模型的接手。升级前的来源轮次没有 Hook 计数库，实际达到预警后走 `recover --offer`，完成独占派发、App 建聊、来源登记、摘要核验、接手和在途任务恢复。目标会话显示 `takeover=verified`、`follow=linked`，模型与工具事件持续增加，且在第 28、48 次请求分别触发了过程提醒。接手首轮没有普通用户提交。两条 502 EOF 路由之后出现成功路由，未观察到对应的 Hook 失败事件。

隔离桌面宿主使用本机响应验证了第 28、48、68 次提醒和未完成工作达到预警后的 `offered`。另一次快速工具调用实验在末条回复已完成时停在 `idle`，未满足该实验原先要求的 `offered` 断言。随后用回归测试固定工具先返回的顺序，确认已完成时正常结束，仍有工作时仅触发一次 `offered_stop`。停止复核有新证据时连续触发 3 次，无新增进展时只触发 1 次。正式来源使用升级恢复入口，尚未在一个全程运行新版的正式来源上验证自然预警直至接手的全部步骤。临时失败后解除 Hook 阻塞、取消、预算和并发边界由回归测试覆盖。

0.5.0 已用 Codex Desktop 自带的 App Server 和本机测试响应验证同一轮的 Stop 行为。每次提供新阶段证据时，初始请求后发生 3 次自动复核，第四次停止事件正常结束。仅有明确继续指令、没有新增任务进度时，复核 1 次后结束。两组都在同一轮内完成。该测试使用隔离的本地响应，不验证供应商计费、真人交互或线上请求上限。

升级前保留旧安装备份和配置。安装器可能清理仍被原会话引用的插件目录。若升级窗口内出现 Hook 失败，先用 `status` 核对 `logged_hook_failures`、`identified_hook_requests` 和 `route_gap`，再用新加载的宿主检查六项 Hook 的版本、来源和信任状态。路由计数可以补齐请求总数，不能还原丢失的事件。不要重放用户输入。

在已审阅的 0.4.1 隔离副本上，使用桌面程序自带的 App Server 和本机测试响应，确认“请继续”附加一次上下文，包含该短语的提问没有附加，两次各产生一次请求。另一次本机测试中，工具完成后注入了一次自动预警，状态为 `offered`。真实桌面环境已验证旧会话补处理后创建一次新对话、回写目标和接手回执。0.4.2 已用实际记录只读核对接手首轮，接手后再次自动预警及防重走隔离回归测试。

在市场根目录运行 `python -X utf8 -I -B scripts/verify.py`，由该入口执行 unittest discover。测试覆盖来源筛选、阈值、重复事件、日志补计、链接、文件保护、接手冲突、分项目存储、旧库衔接、阶段摘要、状态查询、按轮次授权、撤销、主线程与子代理输入隔离、续接后的再次预警，以及任务编排的重复轮次、依赖循环、原子预留、会话绑定、阻塞恢复和规划提示。

在隔离的临时 CODEX_HOME 中，使用 App 自带的插件管理器及 App Server，通过标准输入输出模拟桌面客户端，模型响应来自本机 HTTP 测试服务。验证了安装、六个 Hook 的识别与信任状态、182,000 tokens 触发、工具完成后提醒、手动触发、按轮次保存、链接解码与回读、一次性自动提示和其他模型排除。子代理归属另用测试事件回放。真实 App 的独立新对话曾完成只读续接验收。供应商上限尚未独立确认。

[官方子代理说明](https://learn.chatgpt.com/docs/agent-configuration/subagents) · [官方 Hook 事件与审阅说明](https://learn.chatgpt.com/docs/hooks) · [桌面端深层链接参数](https://developers.openai.com/codex/app/commands/#deep-links) · [手动安装插件与生命周期 Hook](https://developers.openai.com/plugins/build/plugins/#bundled-mcp-servers-and-lifecycle-hooks)
