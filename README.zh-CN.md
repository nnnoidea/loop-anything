# Loop Anything

[English](README.md) | **简体中文**

**把长 Skill 变成看得懂、拆得开、改得动的工作流。**

研究、训练、分析，单步都能交给 Agent。步骤一多、轮次一长，整套过程却越来越难掌握：进展藏在对话里，修改牵动整篇说明，Agent 反复读上下文、查外部任务。

Loop Anything 用**可视化流程**和**按职责拆分的 Skill**，把这套过程组织起来。你提供目标和已有 Skill，平台 Skill 指导你的 Agent 完成拆分与构建。

## 看清整个流程，也看清每一步

哪些环节由 Agent 判断，哪些交给脚本执行，结果怎样流向下一步，都能在图中看见。运行时，进度、结果、等待和异常有明确的位置。

![Auto Research 的整体流程与节点侧栏](docs/images/loop-overview.jpg)

*Auto Research 的流程定义实拍：八个节点、两类执行方式，点击节点查看用途、实现与状态转移。*

想调整流程时，可以直接指着某个节点与 Agent 讨论：**“这一段换个方法，其他部分继续沿用。”**

## 把长 Skill 拆开，让每一段都容易修改

整套业务 Skill 共用一个入口，写清目标、共同约束和交付标准。业务节点说明本步如何产出结果。需要根据结果判断下一步时，路由 Agent 按自己的推进说明做决定。

说明如何按职责组织，示意如下：

```mermaid
flowchart TB
    source["已有的长 Skill"] --> builder["平台 Skill 指导 Agent 拆分"]
    builder --> loop["Loop 主入口：目标、共同约束与交付标准"]
    loop -. 按需引用 .-> research["研究节点<br/>研究方法与判断依据"]
    loop -. 按需引用 .-> experiment["实验节点<br/>脚本与执行契约"]
    loop -. 按需引用 .-> analysis["分析节点<br/>解读结果，给出证据"]
    loop -. 按需引用 .-> route["路由 Agent<br/>依据证据选择下一步"]
    classDef agent fill:#eee9f7,stroke:#8061bc,color:#302244
    classDef script fill:#e8f1f8,stroke:#367db5,color:#193b55
    class research,analysis,route agent
    class experiment script
```

**每一段都可以单独理解、修改和验证。** 调整数据处理方法，可以集中修改对应节点；保持输入输出契约后，其他环节继续复用。Agent 按当前任务读取说明，减少无关上下文和重复指令，也降低长程执行中的漂移风险。

初版可以保留灵活性：确定的动作交给脚本和状态机，需要临场判断的地方交给流程 Agent。运行几轮后，你和 Agent 再把稳定路径固化成规则，让流程逐步成熟。

## 长程任务，少一些空转

![Agent 运行长程 Loop 的四个痛点](docs/images/long-loop-pain-points.svg)

训练还在排队，Agent 可以先结束本次工作。平台通过脚本检查或事件等待接管后续，条件满足后再推进任务。进度与结果持续保留，后续工作有据可查，减少反复轮询、重读说明和重建上下文带来的时间与 token 开销。

任务也可以交给其他机器上的 Agent 或脚本执行；需要外援时，协作结果会回到原来的工作中。

## 从你已有的 Skill 开始

把本 README、你的 Skill 和目标交给 Agent：

> 帮我把这份 Skill 变成 Loop。按职责拆分节点，画清流程和节点关系，把长时间等待交给平台。先保留需要临场判断的部分，跑起来后再逐步优化。

- [安装与开始使用](docs/installation.md)：让 Agent 完成平台与 Skill 配置，也可先本地预览。
- [使用手册](docs/user-guide.md)：查看进度、结果和运行操作。
- [平台 Skill](skills/loop-anything-platform/SKILL.md) 指导构建者设计、编辑和验证 Loop 定义。
- [派单与结果](skills/loop-anything-platform/references/dispatch.md) 和[本机调度](skills/loop-anything-platform/references/local-scheduling.md)是平台 Skill 的按需参考。
- [开发说明](docs/development.md)：参与开发、测试和构建。

## 安装与空间

执行 `python3 install.py` 安装 Loop Anything，一次具备本地工作台、任务工具和团队连接能力，无需选择安装角色。

- **本地空间**：管理自己的任务、定时安排和记录。
- **团队空间**：连接团队平台，共享工作与协作。

按已记录地址自动选择：只有一个就使用它，两个都有时优先团队；用户可手动修改默认，也可恢复自动选择。用 `loop-anything spaces` 配置，或在本地网页的「设置 → 常规 → Agent 与启动器偏好」中修改。空间决定工作归属，不决定任务执行机器；团队任务也可由本机 Agent 执行。

安装和升级见[安装说明](docs/installation.md)。接单和定时任务需要明确启动，安装本身不会启动它们。
