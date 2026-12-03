# Loop Anything

[English](README.md) · **简体中文** · [本地预览](#在本地打开平台) · [安装](docs/installation.md)

**Loop Anything 让你和 Agent 把长期任务做成看得懂、能持续运行的工作流程。** 把已有的工作说明（Skill）和脚本交给 Agent，平台提供的 Skill 会指导它按职责拆分步骤，组成可重复运行的 **Loop**。你可以在网页上沿着流程图看清每一步由谁执行、交付什么，再指出想改的那一步。

比如训练要跑一夜，提交任务后就可以结束会话。只要平台保持运行，它会跟踪训练，模型就绪后按既定规则推进预测和评估。到了需要判断下一轮实验的决策点，平台再唤醒 Agent，让它读结果、做决定。

![平台工作台总览。访谈整理和模型实验正在运行，上周的评测摘要已经归档，右侧汇集需要处理的事项和团队需求。](docs/images/workbench-overview.png)

*工作台、运行页和需求看板的截图使用模拟数据。*

## 怎样把长 Skill 拆开，只改需要变化的那一步？

一份研究 Skill 往往要回答三个问题。整个研究要遵守什么约束？每个实验步骤怎么做？拿到结果后如何决定下一步？构建 Loop 时，Agent 把共同约束和完成标准放在主说明里，把训练、评估等方法放在各自的节点，把推进策略交给负责决策的 Agent。这样，执行某一步时可以按需读取相关说明。

下面是 Auto Research 和 Debate 版在构建时保存的流程图。沿着「研究语义决策」往下看，左图直接安排实验，右图先把提案交给「实验价值审查」。在平台中点开一个节点，还可以查看它的职责、输入和输出。[查看节点详情截图](docs/images/loop-editor.png)

| Auto Research | Auto Research · Debate |
| --- | --- |
| [![Auto Research 原图。研究决策直接安排本轮实验，评估结果可供下一轮决策使用。](docs/images/auto-research-flow.png)](docs/images/auto-research-flow.png) | [![Debate 版原图。研究提案先经过实验价值审查，通过后安排实验，退回时带反馈修订，暂缓时记录原因。](docs/images/auto-research-debate-flow.png)](docs/images/auto-research-debate-flow.png) |

假设你想加一条要求：“开始新实验前，先判断它值不值得做。”构建 Agent 可以把这项判断写进独立的审查节点，再接好三个出口。通过就安排实验，退回就带着反馈修改提案，暂缓就记下原因。两版复用了原有的数据、训练、预测和评估步骤，用户已经指定的实验也都可以直接安排。

第一版可以先让 Agent 处理拿不准的分支。跑过几轮后，你和 Agent 可以对照运行记录，把每次都按同一条件推进的步骤写成规则，让 Agent 集中处理仍需权衡的决定。

## 换个会话，也能接着做

一项长期工作有自己的 **Timeline**，用来保存目标、限制、进展和结果。一次具体执行叫 **Run**。想知道“上次试过什么”，就看 Timeline。想知道“这次为什么还在等”，就打开对应的 Run。接手的队友或 Agent 可以沿用这条 Timeline 上的目标和证据，即使换一种 Loop 做下一轮，也能从已有进展继续。

![运行详情中，同一训练步骤用两张卡片展示不同的研究问题。基线已完成，候选模型正在第 3/8 轮。](docs/images/run-workspace.png)

任务卡可以显示流程作者选定的字段。图里两张卡都叫「训练检索模型」，但各自的 `question` 和训练进度说明了哪组在测基线、哪组在验证难负样本。

## 在同一个目标下协作

团队开会分好工后，把目标、约束和各项工作的 Timeline 记在「协作目标」里。做访谈的人可以发布纪要，做分析的人接着引用纪要、汇总结论。团队可以在同一处查到已有进展和成果，整个过程无需代码库。

![协作目标下的需求看板。左侧是公开征集样例，右侧是两个指定模型的产物等待，一份已回报，一份仍在等待。](docs/images/goal-needs.png)

有人能提供误召回样例吗？这样的问题可以直接发到目标下的「需求看板」。如果评测依赖一份正在训练的模型，就关联那个产物版本。评测组能在自己的 Timeline 查看上游进度，回报后再核对产物是否可用。配置通知渠道后，公开需求也能发到团队群。

## 在本地打开平台

在仓库根目录执行以下命令，需要 Python 3.9 或更高版本。预览期间保持终端运行。

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

打开[本地工作台](http://127.0.0.1:8877/#work/overview)。新的预览库会从空的工作台开始，[Loop 库](http://127.0.0.1:8877/#loop_definitions)里有可浏览的内置模拟流程。

开始记录自己的工作时，按安装指南运行 `python3 install.py` 并给常用的 Agent 加载平台 Skill。本地空间保存个人工作，连接团队空间后可以与同事共享目标和进展。

[安装与升级](docs/installation.md) · [工作台使用手册](docs/user-guide.md) · [Agent 接入](docs/agent-integration.md) · [平台 Skill](skills/loop-anything-platform/SKILL.md) · [开发说明](docs/development.md)
