# Loop Anything

**English** · [简体中文](README.zh-CN.md) · [Local preview](#open-the-platform-locally) · [Install](docs/installation.md)

**Loop Anything helps you and your agent build workflows you can inspect, run, and improve over time.** Give your agent the instructions you already use for a job (a Skill) and your scripts. The platform Skill guides the agent in dividing the work into steps with distinct responsibilities. Together they form a reusable **Loop**. Open its diagram to see who handles each step, what it delivers, and where to make a change.

Suppose a training job takes all night. You can end the chat after submitting it. While the platform is running, it tracks the job and can advance to prediction and evaluation when the model is ready. When the workflow reaches a decision about the next experiment, the platform wakes an agent to read the results and make that call.

![The platform workbench shows interview analysis and a model experiment in progress, last week’s evaluation summary completed, and team requests alongside items needing attention.](docs/images/workbench-overview.png)

*The workbench, Run, and needs board screenshots use simulated data.*

## Split a long Skill so you can change one step

A research Skill often mixes three concerns. What constraints apply to the whole study? How should each experiment run? Which results warrant another round? When building a Loop, the agent keeps shared constraints and completion criteria in the main instructions, puts training and evaluation methods with their respective nodes, and gives the decision-making agent the criteria for choosing the next step. Each agent can read the instructions relevant to its part of the work.

These diagrams were saved when Auto Research and its Debate variant were built. Follow the research decision near the top. On the left it schedules the experiment directly. On the right it sends a proposal for review first. In the platform, selecting a node also reveals its responsibility, inputs, and outputs. [See the node detail view](docs/images/loop-editor.png)

| Auto Research | Auto Research · Debate |
| --- | --- |
| [![Original Auto Research diagram. The research decision schedules an experiment directly. Evaluation provides evidence for a follow-up decision.](docs/images/auto-research-flow.png)](docs/images/auto-research-flow.png) | [![Original Debate diagram. A proposed experiment goes to review. Accept schedules it, revise sends feedback to the proposer, and hold records the reason for deferral.](docs/images/auto-research-debate-flow.png)](docs/images/auto-research-debate-flow.png) |

Suppose you ask your agent to “check whether a proposed experiment is worth running before scheduling it.” The agent building the Loop can give that review its own node and connect three outcomes. Accept schedules the experiment, revise returns feedback, and hold records the reason for deferral. Both versions reuse the existing data, training, prediction, and evaluation steps. Experiments the user has explicitly requested can go straight to execution in either version.

In an early version, let an agent handle decisions you are still working out. After a few runs, you can review the actual decisions together and turn a consistently applied condition into a rule. The agent can then focus on the decisions that still need judgment.

## Pick up where the last session ended

A **Timeline** keeps the objective, constraints, progress, and results for one piece of work. A **Run** is one execution. Read the Timeline to see what has already been tried. Open a Run to find out why a particular step is waiting. A teammate or another agent can pick up the objective and evidence on that Timeline, even if they use a different Loop for the next round.

![Two training cards in the Run view. The baseline is complete and the candidate is on epoch 3 of 8. Each card shows its own research question.](docs/images/run-workspace.png)

Task cards can display fields chosen by the workflow author. Here, two cards have the same training step name. Each experiment’s `question` and reported progress distinguish the baseline from the test of harder negative samples.

## Work toward a shared goal

After the team divides up the work, record the objective, constraints, and relevant Timelines under a **shared goal**. An interviewer can publish notes there and an analyst can cite them in the findings. Both can check progress and earlier contributions, even on projects without a code repository.

![The needs board for one goal. An open request asks for examples of false matches. Two requests track specific model outputs, one reported and one pending.](docs/images/goal-needs.png)

Post an open request on the goal’s **needs board** when anyone on the team could help. If evaluation depends on a particular model, link the request to that output version. Evaluators can check upstream progress on their own Timeline and inspect the reported artifact before starting. With a notification channel configured, open requests can also reach the team chat.

## Open the platform locally

Run this command from the repository root with Python 3.9 or later. Keep the terminal open while using the preview.

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

Open the [local workbench](http://127.0.0.1:8877/#work/overview). A fresh preview starts with an empty workbench. The [Loop library](http://127.0.0.1:8877/#loop_definitions) includes simulated workflows you can explore.

To start tracking your own work, follow the installation guide to run `python3 install.py` and load the platform Skill into your agent. Use a local space for personal work, or connect to a team space to share goals and progress with colleagues.

[Installation and upgrades](docs/installation.md) · [Workbench guide](docs/user-guide.md) · [Agent integration](docs/agent-integration.md) · [Platform Skill](skills/loop-anything-platform/SKILL.md) · [Development](docs/development.md)
