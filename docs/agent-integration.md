# 用户 Agent 启动与命令接入

安装平台、安装 Skill 和连接检查见[安装与升级说明](installation.md)。通过 `edit_loop(action="set_implementation")` 直接绑定用户提供的 Agent 命令。团队共享部署、NAS/HTTP 客户端（含本机接单执行）见[团队运行说明](../skills/loop-anything-platform/references/team-runtime.md)，无需每个终端再建服务数据库。

## 用当前 Agent 启动 Run

由用户的交互 Agent 使用平台工具启动或接续 Run。先用 `list_loops` 和 `read_loop` 确认已安装的 Loop key、作者说明和所需输入；也可为常用业务 Loop 导出极薄启动器 Skill（`loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-目录> --replace`），使日常业务提问直接命中对应 Loop。

1. 调用 `start_run`，提供 `request_id`、Loop 的 `key`、`title` 以及目标或已有 `timeline_id`。返回 Run 和 Timeline 的标识。当前对话需要条件唤醒时，用 `work_session(action="register")` 和 `wait_for` 登记。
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

## 可选聊天桥接与通知适配

用户可选择任意能调用本机 Agent 的聊天桥接。桥接负责聊天接入和 Agent 会话；Agent 通过同一组平台工具操作 Run，平台通过通用命令接口发送通知。终端使用不需要桥接。

完整契约见[通知接口](../skills/loop-anything-platform/references/notifications.md)。平台提供 [cc-connect 适配器](../skills/loop-anything-platform/references/cc-connect.md)作为第一个可用示例；其他实现按相同输入和回执契约接入，无需修改 Engine、Loop 或注册插件。个人接收目标保存在 Run 设置中，不随 Loop 包共享。

通信群组按机器独立绑定通知入口。没有聊天来源的新群组请求，通知默认优先动作发生方，其次直接请求发起方，均无入口则仅记录；来源继续持久生成、去重并保存回执。发送失败或结果未知不自动切换机器。详见[群组通知优先级](../skills/loop-anything-platform/references/communication.md#per-machine-group-outlets-and-priority)。

## 跨入口继续同一 Run

终端或聊天桥接背后的 Agent 连接同一个平台实例。`list_runs` 定位已有运行；`read_timeline` / `read_run(view="next")` / `read_task` / `read_timeline_data` / `read_run(view="plans")` 无 token 时仅从当前快照读取，不取得写入权。客户端通过 `control_run(action="submit_request")` 提交修改；托管执行使用提供的身份和原有工具，完成后 `finish`。托管节点使用唤醒身份，错误或过期 token 不会自动放宽范围。`read_timeline` 的 `read_only=true` 明确表示没有操作权，带令牌读取仍按原范围展示。显式无效令牌报错。Run 目标、约束、决定、结果和任务是共同上下文，聊天记录与通知目的地不承担状态同步。

## 本机具名外援与群组远端 Agent

使用通信群组时，每台机器保留独立平台与数据库。正式远程节点通过 Agent dispatch 接入；临时外援和普通对话通过统一 `collaborate(action="request")` 接口调用本机具名目录或明确群组。已有本机 Agent 不会因为加入群组而被远端启动。

远端上下文提供本机 platform_client 和限定的 platform_url，原 `read_task` / `report_task` / `finish` 工具经此入口回到来源 Run；模型/CLI 配置不被平台替换。结果仍需结构化提交。消息尚未确认的 pending 回执不等于成功。包内资源分块传递并核验，业务产物使用可访问的共享引用。详细配置见[通信说明](../skills/loop-anything-platform/references/communication.md)。

### Agent 的轻量入口与通信读取

平台 Skill 指导构建、验证和日常平台操作，按需链接通信和本机调度参考；常用业务 Loop 可按需导出薄启动器 Skill。升级后更新 Agent 实际加载的 Skill。

通信查询默认返回精简状态和结果；仅排错时设置 `collaborate(action="read")` 的 `include_logs`（4000 字符默认、16000 上限），沿 `log_cursor`/`log_offset` 继续；`include_details` 单独请求原始上下文和历史。追问保留原始业务上下文及最近结果，外援续跑不携带完整通信档案；原 session 身份与结果契约保持不变。

## 聊天入口通知

飞书入口经 Skill 客户端自动保存原会话；私聊由入口 Bot 回复，群聊的执行确认和结果优先使用具名 Agent 的 `notification_bot={project,platform}` 所映射 Bot，并保持原话题。发送前明确不可用才回退入口，发送结果未知不自动换 Bot。嵌套外援继承原来源；显式通知出口覆盖，无聊天来源保留按机器优先级。先用 `notifications_config(action="read_cc_connect" | "configure_cc_connect")` 接入本机桥接并发现 Bot，再用 `communication(action="config")` 设置具名 Agent 的映射；无需自行拼接命令。接入、直接发送及 API 用法见平台 Skill 的 `references/cc-connect.md`；话题需开启 cc-connect 话题隔离并保留 root session key。

## 编辑与运行范围

Loop 编辑可直接使用平台工具，无需口令或解锁。废弃的 `edit_protection` / `loop_edit_protection` 字段与能力要求不再支持，导入时明确拒绝；草稿 revision 冲突检查、包完整性和已有 Run 快照继续保留。Timeline 写入在同一短事务内按实际执行身份检查 Task 子树范围、当前执行状态、必需输入输出结构与报告去重。

## 通知接入职责

`call.py` 只将聊天入口的渠道、Bot project 和完整 session key 作为 `chat_context` 随 `collaborate(action="request")` / `start_run` 传递；不探测 cc-connect、读取配置或查询飞书，也不提前注册会话。平台保存并复用来源、选择出口与回退，发送适配器直接调用 cc-connect，不自行查询飞书、读取 Bot 凭据或预检渠道权限。配置或桥接不可用仅形成通知错误，任务仍可执行。显式通知出口独立于聊天入口；原话题不静默改投，未知送达不重复发送。

## 向具名 Agent 派单

已连接平台的会话可直接用 `communication(action="status")` 找成员、`collaborate(action="request")` 派单、`collaborate(action="read")` 查结果。只有团队链接时，同一个客户端也可以通过 NAS 或飞书 Base 提交请求。托管节点使用随任务下发的限定工具，平台据此关联当前 Task，并在等待结束后恢复原 session。详见[派单与结果](../skills/loop-anything-platform/references/dispatch.md)。
