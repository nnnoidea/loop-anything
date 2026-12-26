# Loop Anything

[English](README.md) · **简体中文** · [本地预览](#在本地打开平台) · [安装](docs/installation.md)

**Loop Anything 把冗长复杂的 Agent 工作流拆解为可精准编辑、确定性推进、可持续迭代优化的 Loop，让每个团队都能构建并打磨自己的 Loop。** 与其把一整套研究或工程流程塞进一份臃肿的长 Prompt 或单体 Skill，不如把它拆成职责独立的节点——每个节点拥有自己的 Skill、脚本或 Agent——由确定性状态机串联并按需触发。

每个节点都在干净、隔离的上下文里专注完成本步工作，中央平台持久保存业务状态、产物和完整执行轨迹。需要跑一夜的训练任务，提交后即可关闭会话：引擎会在后台跟踪作业、按既定规则推进下游步骤，仅在真正需要判断的节点唤醒 Agent，并支持基于真实轨迹做离线 A/B 回放，让每一次 Skill 或路由修改都有据可依。

![平台工作台总览。访谈整理和模型实验正在运行，上周的评测摘要已经归档，右侧汇集需要处理的事项和团队需求。](docs/images/workbench-overview.png)

*工作台、运行页和需求看板的截图使用模拟数据。*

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

- **按需唤醒 Agent，告别常驻轮询**：长时间训练、外部队列、定时器与外部事件均由确定性状态机托管推进；只在明确声明的决策节点带齐证据唤醒 Agent，平时零上下文空转。
- **从 Agent 决策平滑固化为确定性规则**：第一版可以先让决策 Agent 处理拿不准的分支；跑过若干轮后，对照平台沉淀的真实决策轨迹与路由回执，把反复走同一分支的稳定逻辑固化为声明式 `routes` 规则——降低延迟、Token 成本与波动，让 Agent 专注真正需要权衡的判断。
- **持久化 Timeline 与跨会话接续**：**Timeline** 保存一项长期工作的目标、约束、版本化业务状态与结果；**Run** 记录一次具体执行。换个会话、换位队友，甚至升级到新版 Loop，都可以无缝接着做。

![运行详情中，同一训练步骤用两张卡片展示不同的研究问题。基线已完成，候选模型正在第 3/8 轮。](docs/images/run-workspace.png)

任务卡可直接展示流程作者声明的关键字段。图中两张卡共用同一个训练节点，但各自的 `question` 与实时进度清楚区分了基线实验与难负样本实验。

## 基于执行轨迹的离线 A/B Loop 优化

平台上的每一次 Run 都会沉淀结构化轨迹（节点输入、业务状态、决策依据、正式产出以及去重的本地小文件快照），让 Loop 可以像工程代码一样用数据闭环打磨：

1. **轨迹复盘与版本效率分析（`loop-review` 与 Run Facts）**：按 Loop 版本聚合多轮 Run 的成功率、轮次、重试与耗时，逐次核查 Agent 行为与回执，并自动识别可从 Agent 决策固化为声明式规则的高频稳定分支。
2. **沉淀回归用例集（`eval_cases`）**：从历史 Run 中一键收藏出错或关键的决策节点现场（`check_loop(mode="eval_cases", operation="capture")`），冻结当时的上下文与文件快照。用例集保存在平台本地数据库中，绝不随 `.loop.zip` 包导出泄漏业务数据。
3. **隔离环境同场 A/B 离线回放（`replay`）**：先对已发布版本建立基线（`evalrun-A`），在草稿中修改单个节点 Skill 或路由策略后，运行 `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)`。回放在独立临时库与文件沙盒中执行，自动拦截下游任务派发与外部通知，输出字段级 Diff、文件改动与确定性断言对比，确认净收益后再向团队发布新版。

## 中央团队服务器、轻量客户端与 L0 → L1 → L2 平滑接入

团队只需部署并维护**一台中央平台服务**（`serve --space team`，支持 HTTP 与共享 NAS `--team-dir` 混合接入），集中托管 Loop 包、状态机、Timeline 与团队轨迹：

- **大多数成员免安装、零维护**：直接复用纯 Python 3.9+ 标准库实现的便携平台 Skill（`call.py`）和中央网页工作台即可启动与查看 Run；服务端更新时按需执行 `python3 scripts/call.py sync` 同步 Skill。
- **按需启动轻量接单执行端（`receiver`）**：需要用个人开发机跑 Agent 节点或用集群节点跑训练脚本时，启动 `client local` 接单端即可（通过 `spaces --agent-executor` 或 `start_run(agent_executor=...)` 将未绑定 Agent 节点路由到本机，数据与训练脚本留在集群），且中央服务端依然可以基于捕获的共享轨迹做离线回放优化。
- **外部存量实验的 L0 → L1 → L2 渐进式升级路径**：已有训练脚本或外部实验目录的团队无需第一天推倒重写：
  - **L0 · 只读伴随接入**：通过标准探针协议（[companion-probe.md](skills/loop-anything-platform/references/companion-probe.md)）或零侵入只读扫描接入本机/NAS 实验目录，立刻获得统一 Timeline 看板、跨实验横向对比与异常告警，绝不改写原目录或干预宿主机进程。
  - **L1 · 一键生成黑盒 Loop 草稿**：从已接入的外部目录直接生成可编辑的 L1 Loop 草稿——把原有脚本封装为单个执行节点并接上下游 Agent 评审/决策节点——立刻进入平台状态机并开始沉淀可回放轨迹。
  - **L2 · 拆解节点与持续离线优化**：逐步将高价值环节拆成独立节点、绑定各自 Skill、把稳定决策固化为规则，并纳入离线 A/B 回归评测持续演进。

## 分层架构：核心能力 vs. 扩展能力

Loop Anything 清晰划分核心引擎与可选团队扩展，保持架构克制、按需启用：

| 层级 | 包含能力 |
| --- | --- |
| **核心能力（Core）** | 模块化可编辑 Loop、节点契约与多 CLI 模型配置 · 确定性状态机（`plans`、`routes`、`lifecycle`、`waits`、`flow_agent`） · 持久化 Timeline、Run 与实时观测 · 轨迹复盘、版本效率分析与离线 A/B 回放（`eval_cases`、`replay`） · 中央团队服务与轻量接单执行端 |
| **可选扩展（Extensions）** | 外部实验只读伴随与 L0→L1→L2 升级通道 · 团队两级协作目标、合版候选与需求看板 · 跨机具名 Agent 协作与聊天桥接告警（如 `cc-connect` / 飞书） · 独立本机定时调度与条件会话等待 |

### 扩展能力一览：协作目标与需求看板

团队围绕同一个专项或发版目标分工时，可以把多条 Timeline（托管 Loop、手工记录或 L0 外部实验目录）归集到两级**协作目标**下，无需代码库即可同步进展、产出成果与跨组依赖。

![协作目标下的需求看板。左侧是公开征集样例，右侧是两个指定模型的产物等待，一份已回报，一份仍在等待。](docs/images/goal-needs.png)

在目标下的**需求看板**发布公开求助或上游模型产物等待，勾选分项成果生成带来源血缘的合版候选版本；配置通知出口后，关键需求与告警也可同步推送到团队群。

## 在本地打开平台

在仓库根目录执行以下命令，需要 Python 3.9 或更高版本。预览期间保持终端运行。

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

打开[本地工作台](http://127.0.0.1:8877/#work/overview)。新的预览库会从空的工作台开始，[Loop 库](http://127.0.0.1:8877/#loop_definitions)里有可浏览的内置模拟流程。

开始记录自己的工作时，按安装指南运行 `python3 install.py` 并给常用的 Agent 加载平台 Skill。本地空间保存个人工作，连接中央团队空间后即可与同事共享 Loop、执行轨迹与协作目标。

[安装与升级](docs/installation.md) · [工作台使用手册](docs/user-guide.md) · [Agent 接入](docs/agent-integration.md) · [平台 Skill](skills/loop-anything-platform/SKILL.md) · [外部伴随探针协议](skills/loop-anything-platform/references/companion-probe.md) · [开发说明](docs/development.md)
