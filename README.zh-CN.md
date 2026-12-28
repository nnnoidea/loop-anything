# Loop Anything

[English](README.md) · **简体中文** · [本地预览](#在本地打开平台) · [安装](docs/installation.md)

**Loop Anything 把冗长复杂的 Agent 工作流拆解为可精准编辑、确定性推进、可持续迭代优化的 Loop，让每个团队都能构建并打磨自己的 Loop。** 与其把一整套研究或工程流程塞进一份臃肿的长 Prompt 或单体 Skill，不如把它拆成职责独立的节点——每个节点拥有自己的 Skill、脚本或 Agent——由确定性状态机串联并按需触发。

每个节点都在干净、隔离的上下文里专注完成本步工作，中央平台持久保存业务状态、产物和完整执行轨迹。需要跑一夜的长任务，提交后即可关闭会话：引擎会在后台跟踪作业、按既定规则推进下游步骤，仅在真正需要判断的节点唤醒 Agent，并支持基于真实轨迹做离线 A/B 回放，让每一次 Skill 或路由修改都有据可依。

![平台工作台总览。](docs/images/workbench-overview.png)

*截图使用模拟数据。*

## 把长 Loop 拆成独立节点：精准可编辑与干净上下文

一份单体工作流 Skill 往往把三件事混在一起：全局约束、单步执行方法、下一步推进策略。流程一长，Agent 每次唤醒都要背负大量无关说明，改一处规则也容易牵动全局。

Loop Anything 把指令清晰拆分为三层：

- **Loop 主手册（Handbook）**：只放共享目标、全局约束与完成标准。
- **节点 Skill 与脚本**：每个业务节点拥有独立的输入输出契约与方法说明，派发时只携带本节点所需上下文——干净隔离、互不干扰。
- **决策路由（Decision Routes）**：仅在需要语义权衡的分支挂载判断依据，与固定流转解耦。

下面是 **Auto Research** 与 **Debate** 版在构建时保存的流程图。沿着顶部的「研究语义决策」往下看：左图直接安排实验；右图只插入了一个独立的「实验价值审查」节点并接出三个明确出口（通过、退回修订、暂缓），原有的准备数据、训练、预测和评估节点原封不动复用。在网页中点开任意节点，即可查看职责、契约、输入和输出。[查看节点详情截图](docs/images/loop-editor.png)

| Auto Research | Auto Research · Debate |
| --- | --- |
| [![Auto Research 原图。研究决策直接安排本轮实验，评估结果可供下一轮决策使用。](docs/images/auto-research-flow.png)](docs/images/auto-research-flow.png) | [![Debate 版原图。研究提案先经过实验价值审查，通过后安排实验，退回时带反馈修订，暂缓时记录原因。](docs/images/auto-research-debate-flow.png)](docs/images/auto-research-debate-flow.png) |

同一套 Loop 可以跨团队、跨工具复用：原生支持 `codex`、`claude`、`gemini` 及通过 `model_flag` 接入的自定义 Agent CLI，通过 `LOOP_ANYTHING_DEFAULT_MODEL` 或接收方配置指定模型（无硬编码模型锁死），并可通过节点级 `skill_addendum` 为不同团队补充轻量说明，无需复制分叉整份 Loop 定义。

## 确定性状态机与「Agent 决策 → 规则固化」

平台引擎接管依赖就绪检查、并发调度、失败重试、持久化等待与崩溃恢复：

- **按需唤醒 Agent，告别常驻轮询**：长时间作业、外部队列（支持经典 `command` + `observe` 轮询或免轮询的被动 `report_task` 回调与 `wait_timeout` 超时路由）、定时器与外部事件均由确定性状态机托管推进；只在明确声明的决策节点带齐证据唤醒 Agent，平时零上下文空转。
- **Run 实时活状态机流程图**：每个 Run 顶部直接渲染活状态机流程图，用实线区分确定性 `routes` 转移、虚线区分按需唤醒的 `flow_agent` 决策边，并联动任务卡、产出与实时观测曲线。
- **从 Agent 决策平滑固化为确定性规则**：第一版可以先让决策 Agent 处理拿不准的分支；跑过若干轮后，在 **Loop「复盘与演进」（`#rsi`）** 页面查看版本效率对比（`version_efficiency`）与自动提取的规则固化建议（`route_graduation_hints`），把反复走同一分支的稳定逻辑固化为声明式 `routes` 规则——降低延迟、Token 成本与波动。
- **持久化 Timeline 与跨实验横向对比**：**Timeline** 保存一项长期工作的目标、约束、标签（在「工作台 → 总览」自动按 `project:*` 零录入聚合项目脉搏）、可选外部需求链接（`external_ref`）、版本化业务状态与结果；**「横向对比」（`#work/compare`）** 支持原生 Run 与外部上报工作流同台绘制指标曲线并自动高亮参数/配置差异（`config_diffs`）。

![运行详情中的任务卡片展示。](docs/images/run-workspace.png)

## 基于执行轨迹的离线 A/B Loop 优化

平台上的每一次 Run 都会沉淀结构化轨迹（节点输入、业务状态、决策依据、正式产出以及去重的本地小文件快照），让 Loop 可以像工程代码一样用数据闭环打磨：

1. **轨迹复盘、版本效率与规则固化（`#rsi` 与 `read_run(view="facts")`）**：按 Loop 版本聚合多轮 Run 的完成率、轮次、重试与耗时（`v1 → v2`），逐次核查 Agent 行为与回执，并自动识别可从 Agent 决策固化为声明式规则的高频稳定分支。
2. **沉淀并锁定回归用例集（`eval_cases`）**：从历史 Run 中一键收藏出错或关键的决策节点现场（`check_loop(mode="eval_cases", operation="capture", locked=true)`），冻结当时的上下文、断言与文件快照；已锁定用例需授权调用方显式 `unlock=true` 才可修改或删除。用例集保存在平台本地数据库中，绝不随 `.loop.zip` 包导出泄漏业务数据。
3. **隔离环境同场 A/B 离线回放、`draft_only` 安全护栏与发布别名（`#evals` 与 `replay`）**：先对已发布版本建立基线（`evalrun-A`），在草稿中修改单个节点 Skill 或路由策略后，运行 `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)`。自动优化类元循环 Run 可开启服务端强制的 `draft_only: true` 护栏（允许改草稿、抓新用例和跑回放，拦截发布、别名变更、归档/删除与篡改锁定用例）。验证净收益后发布不可变版本，并通过**发布别名（`manage_loop(action="set_alias")`）**原子切换或一键回滚，运行中的 Run 始终锁定启动时的版本快照不漂移。

## 中央团队服务器、无头执行端与 Agent 原生外部工作流接入

团队只需部署并维护**一台中央平台服务**（`serve --space team`，支持 HTTP 与共享 NAS `--team-dir` 混合接入），集中托管 Loop 包、状态机、Timeline 与团队轨迹：

- **大多数成员免安装、零维护**：直接复用纯 Python 3.9+ 标准库实现的便携平台 Skill（`call.py`）和中央网页工作台即可启动与查看 Run；服务端更新时按需执行 `python3 scripts/call.py sync` 同步 Skill。
- **无头客户端执行端（`client local`）**：需要用个人开发机跑 Agent 节点或用集群节点跑脚本时，启动 `client local` 接单端即可（`accept_kinds: ["agent"]` 配合 `spaces --agent-executor` 或 `start_run(agent_executor=...)` 将未绑定 Agent 节点路由到本机，脚本留在集群），且中央服务端依然可以基于捕获的共享轨迹做离线回放优化。
- **外部工作流主动上报与 Agent 迁移交接（零目录轮询、零领域解析器）**：团队已有的训练脚本、评测套件或数据流水线无需第一天重写，也无需把本地目录暴露给中央服务器：
  - **主动上报直写统一 Timeline（`report_external` / `POST /api/external/report` / `wrap_external.py`）**：由最懂流程语义的外部 Agent（或失败静默降级的脚本回调、零改代码客户端包装器 `scripts/wrap_external.py --steps`，同时兼容 HTTP 与 `nas:///` ToolMailbox）按稳定的 `external_key` 主动上报有序步骤骨架 `steps`（渲染为可视化步骤进度轨道与总览进度胶囊）、轮次、指标、配置与报错，立刻获得团队总览 Sparkline、服务端心跳超时看门狗、事件级告警与跨实验配置 Diff 横向对比（[external-push.md](skills/loop-anything-platform/references/external-push.md)）。
  - **向 Agent 移交迁移为原生 Loop（复用同一 Timeline）**：当外部工作流反复报错或需要沉淀为团队可编辑资产时，在总览卡或详情页点击 **「✦ 复制迁移指令给 Agent」**（`GET /api/topics/<id>/handoff`），平台打包已沉淀阶段、指标名、配置键、历史故障与原 `timeline_id` 交给用户的 Coding Agent；由 Agent 结合本地源码拆解为 2–4 个独立节点与确定性重试/路由，并在**原 Timeline ID** 上无缝接续。

## 聚焦主线的分层架构：核心能力 vs. 扩展能力

Loop Anything 坚持极致克制，每一处能力都直接服务于「节点可编辑 + 状态机按需触发 + 团队轨迹看板 + 离线 A/B 优化」主线：

| 层级 | 包含能力 |
| --- | --- |
| **核心能力（Core）** | 模块化可编辑 Loop、节点契约、`skill_addendum` 与多 CLI 模型配置 · 确定性状态机（`plans`、`routes`、`lifecycle`、`waits`、`flow_agent`、被动外部回调与 `wait_timeout` 超时路由） · 持久化 Timeline（`tags` 零录入 `project:*` 聚合、`external_ref`）、Run 实时活状态机流程图、观测曲线与跨 Timeline 配置 Diff 横向对比 · 发布别名（`alias -> 不可变版本` 原子切换/回滚与 Run 版本锁定） · Loop 复盘与演进（`version_efficiency`、`route_graduation_hints`）、锁定回归用例集（`locked`）、离线 A/B 回放与服务端 `draft_only` 安全护栏 · 中央团队服务、无头执行端（`client local`）与共享资源 |
| **可选扩展（Extensions）** | Agent 原生外部工作流主动上报（`report_external`、`POST /api/external/report`、`wrap_external.py`）含 Agent 声明步骤骨架与进度轨道、服务端心跳看门狗与迁移交接（Migration Handoff） · 统一单通道事件级通知管道（`fault` / `stall` / `waiting_user` / `completed` / `highlight`），原生支持通用 HTTP Webhook 与 Command 出口（IM 桥接通过可选 `contrib/transports/` 脚本按需接入） · 按 Run 显式开启的故障恢复策略与独立 SQLite 写可用性监护进程（`recovery-guardian`，见[恢复与监护说明](docs/recovery-guardian.md)） |

## 在本地打开平台

在仓库根目录执行以下命令，需要 Python 3.9 或更高版本。预览期间保持终端运行。

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

打开[本地工作台](http://127.0.0.1:8877/#work/overview)，或直接浏览[Loop 库](http://127.0.0.1:8877/#loop_definitions)。

开始记录自己的工作时，按安装指南运行 `python3 install.py` 并给常用的 Agent 加载平台 Skill。本地空间保存个人工作，连接中央团队空间后即可与同事共享 Loop、Timeline 与执行优化轨迹。

[安装与升级](docs/installation.md) · [工作台使用手册](docs/user-guide.md) · [Agent 接入](docs/agent-integration.md) · [平台 Skill](skills/loop-anything-platform/SKILL.md) · [外部工作流主动上报与迁移](skills/loop-anything-platform/references/external-push.md) · [按 Run 故障恢复与独立监护](docs/recovery-guardian.md) · [开发说明](docs/development.md)
