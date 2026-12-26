# 用户 Agent 启动与命令接入

安装平台、安装 Skill 和连接检查见[安装与升级说明](installation.md)。通过 `edit_loop(action="set_implementation")` 直接绑定用户提供的 Agent 命令。团队共享部署、NAS/HTTP 客户端（含本机接单执行）见[团队运行说明](../skills/loop-anything-platform/references/team-runtime.md)，无需每个终端再建服务数据库。

## 用当前 Agent 启动 Run

由用户的交互 Agent 使用平台工具启动或接续 Run。先用 `list_loops` 和 `read_loop` 确认已安装的 Loop key、作者说明和所需输入；也可为常用业务 Loop 导出极薄启动器 Skill（`loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-目录> --replace`），使日常业务提问直接命中对应 Loop。

1. 调用 `start_run`，提供 `request_id`、Loop 的 `key`、`title` 以及目标或已有 `timeline_id`（可无缝接续一条外部主动上报的 Timeline）。返回 Run 和 Timeline 的标识。
2. 若当前工作运行在平台状态机之外（如外部脚本或黑盒流水线），外部 Agent 可直接调用 `report_external`（或通过 `POST /api/external/report` / `scripts/wrap_external.py`）上报轮次、指标、配置、产物与异常，写入统一 Timeline 并接入跨任务对比与停滞告警。
2. 用 `read_run(view="snapshot")` 查询执行，用 `read_timeline` 了解业务进度。通过 `control_run(action="submit_request")` 执行明确的运行控制。需要编排时可调用 `acquire_run` 取得临时操作身份，完成后调用 `finish`。
3. Loop 的规则、依赖和业务节点负责常规推进。需要语义判断时，在构建 Loop 时声明 `flow_agent: true` 路由。若只在固定规则未覆盖时调用 Agent，就把这些情况写成互补条件。平台执行所有命中的路由，记录触发依据和决定。

例如，执行 `python3 scripts/call.py start_run --arguments @启动参数.json`，参数可写成 `{"key":"research@1","title":"复核第一轮实验","request_id":"research-round-1","timeline_id":"已有 Timeline 的 ID"}`。直接接入 HTTP 时，通过 `POST /api/runs` 启动，通过 `POST /api/tools` 查询和控制，POST 使用 JSON。Skill 客户端继续将已有工作的调用发往原平台。

节点方法可直接写在 `instructions`，也可只绑定带 `content` 或 `path` 的 Skill。决策路由上的 `instructions` 随本次触发交给路由 Agent，需要引用文件时可用 `skill_path`。

每个 Task 的派发带上执行身份和工具入口、目标与限制、共同手册、本角色指令和 Skill、任务输入及来源、参数、输出契约和当前可报告的事件。较早的业务进度用 `read_timeline` 查，业务状态用 `read_timeline_data(collection="state")` 查，指定版本的来源正文用 `read_timeline_data(collection="results")` 查。

路由另外收到本次触发和证据、候选节点的职责、计划名、已有任务和路由回执，以及当前 Run 的派发和结束规则。选定节点后，需要完整输入契约时用 `read_loop` 指定 `node_id`，本机平台入口同时传 `key=loop_key`。计划定义通过 `read_run(view=plans)` 获取。

节点派发的 `tools` 列出当前入口的全部工具。本机节点展开报告和结束工具的参数，路由额外展开 `edit_tasks`。具名接单端还展开请求完成和回执工具。宿主自动捕获可识别的原生会话；无法捕获且需要恢复时可手动登记。其余工具保留一句用途，使用 `python3 PLATFORM_CLIENT list --name 工具名` 可查看完整参数。`bound` 列出客户端自动填写的字段，`required` 列出调用方需要填写的必填字段。

## 网页与 Agent 的分工

网页只读展示 Loop、规则、包文件和运行进展，可在 Loop 详情配置默认及节点 Agent 模型，并在 Run 页面执行暂停、恢复、重试或询问回复等运行操作。Loop 构建与修改使用外部 Agent 或源文件；Run 启动由 Agent 或命令行完成。独立网页聊天、网页直接启动按钮和提示词编辑已移除。

节点终端及原 session 属于对应 Run 任务，可查看、交互并恢复任务上下文，不作为修改 Loop 定义的入口。接收方运行配置文件由 `loop_config(action="read_config")` 提供路径，手动或工具修改都只影响之后创建的 Run。

## 后台 Agent：命令与 prompt

平台原样执行用户提供的 argv，按需使用其 cwd/timeout；Agent 未配置 timeout 时不限时。提示词通过标准输入传入。Agent 候选的可选 `prompt` 字符串完整替换默认内容；只有 `{{context}}` 展开成 JSON，不拼接额外指令。缺少该字段时使用平台默认，显式空字符串则发送空内容。

后台上下文提供 run_id、execution_id、task_id、token、scope_task、platform_url、platform_client、loop_key、handbook，以及当前节点的 node_id、instructions、skills。默认派发已包含本节点所需入口正文和工具参数，可按绑定文件所在目录取得条件引用和封装脚本；完整业务状态仍通过作者脚本或平台工具读取。

节点候选的唤醒提示词在网页中只读展示，由 Agent 通过平台工具修改，随 Loop 分享；修改只影响新版本，既有 Run 及执行保留原配置。不再提供网页对话提示词。每个节点直接使用任务下发的共同约束与本角色指令。

实际唤醒记录保存脱敏后的发送内容，供 Agent 通过运行事实与执行尝试工具按需核查；以后修改提示词不改写历史。

默认提示词不强制读取平台手册。作者可用随包脚本封装 Timeline 工具，由节点 Skill 说明业务入口；Agent 只需理解作者接口。封装沿用执行身份、作用范围、正式输出与 finish 约定，没有另一份状态或独立工具注册。

例如，用户选择从标准输入接收 prompt 的 Codex 命令：

```json
{
  "kind": "agent",
  "command": ["codex", "exec", "-"],
  "timeout": 180
}
```

对平台启动的受管 Agent CLI 节点（内置支持 `codex`、`claude`、`gemini`，或通过 `model_flag` 配置的自定义 CLI），模型按“显式节点模型设置 → 显式 Loop 默认模型 → 命令中的模型 → 环境变量 `LOOP_ANYTHING_DEFAULT_MODEL`（未设置时沿用 CLI 原生默认）”依次生效。平台不自动注入工具、MCP 或权限参数，也不需要专用启动器；用户需要的其他参数直接写在 command 中。

结果通过平台工具提交；最终文字不作为业务结果。平台记录执行与失败，Engine 负责命令超时、退出处理、执行身份与 Task 子树范围校验、报告去重、同 Task 与原生会话唯一执行保护，以及已配置的失败恢复。

候选实现与运行时选择见 [Implementation 与 Binding](implementation-selection.md)。

## 实时输出与交互终端

后台 Agent 正在执行时提供实时输出与可选交互终端；关闭页面继续执行，重开可继续连接。已登记可恢复原生会话的成功执行不再保留重复终端全文。

候选设置 `terminal: true` 可在 macOS/Linux 启动交互 PTY，例如 `command: ["codex", "{{prompt}}"]`。`{{prompt}}` 作为一个参数传入完整任务上下文；`{{prompt_file}}` 则提供权限为 0600 的提示词文件路径，供支持文件输入的程序读取。普通命令继续一次性 stdin 提示词，交互命令保留 stdin 给用户输入；所有其他 argv 保持不变。

交互面板连接同一 Agent 进程和操作权；结果仍通过平台工具写入。Agent 调用 `finish` 后，平台关闭交互进程组，防止 CLI 完成任务后持续停留。历史输出保留，重试独立记录。平台重启后标记会话中断并沿用旧操作权恢复规则，不承诺恢复厂商 CLI 会话。Windows 当前只支持普通命令实时输出。

Agent 任务卡片提供「打开会话 / 恢复会话」。平台单独保存 CLI 原生 ID，支持输出识别、Agent 主动登记以及用户明确关联旧会话；恢复签发新操作权，保持原任务结果。候选可设置 agent_cli/resume_command，CLI 记录缺失时明确失败，不使用最近会话代替。

完整配置、限制和验收见 [终端接入说明](../skills/loop-anything-platform/references/terminal.md)。组件本地打包，运行时不访问 CDN。

## 可选通知适配

用户可配置通用 HTTP Webhook（`webhook_url`）或标准 stdin/stdout 命令通知出口（`command`），由平台统一事件管道投递 `fault` / `stall` / `waiting_user` / `completed` / `highlight` 通知；IM 渠道适配脚本按需放在 `contrib/transports/`，核心引擎不含任何特定厂商 IM 逻辑。完整契约见[通知接口](../skills/loop-anything-platform/references/notifications.md)。

## 跨入口继续同一 Run

不同终端或客户端上的 Agent 连接同一个中央平台实例。`list_runs` 定位已有运行；`read_timeline` / `read_run(view="next")` / `read_task` / `read_timeline_data` / `read_run(view="plans")` 无 token 时仅从当前快照读取，不取得写入权。客户端通过 `control_run(action="submit_request")` 提交修改；托管执行使用提供的身份和原有工具，完成后 `finish`。托管节点使用唤醒身份，错误或过期 token 不会自动放宽范围。Run 目标、约束、决定、结果和任务是共同上下文，聊天记录与通知目的地不承担状态同步。

## 远程执行端（Headless Executors）

团队共用中央平台时，可将需要特定环境或算力的节点绑定到无头客户端执行端（`implementation.executor` 或单次 Run 的 `start_run(agent_executor=...)`）。客户端通过 `loop-anything client local` 注册并显式启动 `receiver`；服务端保留状态机、Timeline 与轨迹快照，执行端只负责运行进程并回传结果。详见[团队运行说明](../skills/loop-anything-platform/references/team-runtime.md)。

## 编辑与运行范围

Loop 编辑可直接使用平台工具，无需口令或解锁。废弃的 `edit_protection` / `loop_edit_protection` 字段与能力要求不再支持，导入时明确拒绝；草稿 revision 冲突检查、包完整性和已有 Run 快照继续保留。Timeline 写入在同一短事务内按实际执行身份检查 Task 子树范围、当前执行状态、必需输入输出结构与报告去重。
