# 候选实现与 Binding

节点描述职责和输入输出契约；Implementation 描述具体怎样执行；Binding 选择本次使用哪个实现。一个节点可以没有实现，也可以有多个实现和可选默认值。选择已有候选不需要复制或重新定义 Loop。

## 定义候选

`implementations` 仍按节点组织。多候选形式为：

```json
{
  "train": {
    "default": "local",
    "options": {
      "local": {"kind": "command", "command": ["python3", "train.py"]},
      "cluster": {"kind": "external", "command": ["python3", "submit.py"], "observe": ["python3", "poll.py"]}
    }
  }
}
```

`default` 可省略或为 null，不擅自挑第一个候选；单候选同样使用 `options` / `default` 结构，不接受裸 `{kind, command, ...}` 简写。

作者调用 `edit_loop(action="set_implementation")`，提供 `draft_id`、`revision`、`node_id`、`implementation_id` 和具体配置。`default:true` 设为 Loop 默认；`default:false` 清除该候选的默认地位；省略不改变默认。已存在的候选可只传 ID 和 default 来调整选择，不必重写命令。`unbind:true` 删除指定候选，并在必要时清除默认。删除候选是编辑草稿，不修改已安装版本或在途 Run。

所有候选沿用节点的输入输出契约。通知出口在平台的命名出口（`notifications_config(action="read_channels" | "set_channels")`）中统一配置，不在 Loop 的 `implementations` 内声明 `$notifications`。

## 使用时选择

选择优先级为：**任务指定 → Run 的节点选择 → Loop 默认**。

- `start_run` 可提供 `bindings:{"train":"cluster"}`，创建同一个 Loop 的 Run。CLI `create/run --bindings 文件.json` 接受相同映射。
- Run 中调用 `control_run(action="change_settings")`，传当前 settings revision 和 `change:{"bindings":{"train":"cluster"}}`。此映射整体替换；省略节点沿用 Loop 默认，节点值 null 表示本次暂不选用。
- 构建任务时，`edit_tasks(action="build_plan")` 可提供 `steps.<step>.implementation`。省略时沿用模板或 Run 默认；空字符串表示撤销模板选择、使用 Run 默认。
- 修改未派发任务或重试失败任务时，`edit_tasks(action="change_task")` 可提供 `implementation`。空字符串恢复继承 Run 默认。重试前仍需确认上一次执行的副作用。
- `read_task` 返回候选配置和当前实际选择。已分派执行保留实际输入和实现；修改默认候选影响后续任务。

Loop 详情页只读展示全部候选和默认值；启动与运行中的候选切换通过上述结构化工具或接收方运行配置文件（`loop_config(action="read_config" | "set_config")`）完成。

## 执行与检查

Engine 只读取选择结果，不自行挑选或失败后自动换实现。每次派发保存 implementation_id 和完整配置；默认变化只影响后续未派发且未明确指定实现的任务。已经派发的脚本、Agent、审批和外部事件继续使用原配置，历史结果保持可追溯。

构建、分享、安装和创建 Run 不要求配齐所有节点。输入就绪、实际需要执行某项任务时，未选用实现会产生明确的 missing_implementation 问题，交由当前 Agent 或既有异常处理路径处理。

smoke 仍逐项报告所有候选的路径、命令及资源问题，不自动修复。候选未就绪不阻止创建 Run；包清单或随包资源损坏仍阻止使用。没有启动实际执行的候选不会因检查而被运行。

兜底也通过声明节点的候选实现选择 Agent。Loop 的 fallback_node 可留空关闭，Run 可覆盖该选择；没有兜底配置时，平台不会遍历其他节点寻找 Agent。

## 群组 Agent 执行

Agent 候选可声明 `dispatch: {"location":"group","agent_id":"实际成员标识"}`（或指定唯一匹配的 `instance_id` / `capability` 由成员目录定向解析，不使用广播或抢单协议）。命令、cwd 和 CLI 登录配置由执行机器的具名 Agent 提供。Run 使用本机配置的群组绑定；未声明 dispatch 的节点保持原本机执行。

远端仍承担同一个业务 Task，结果通过来源平台原有校验写回；它不会复制、调度整个 Run。临时外援另用 `collaborate(action="request")`，不要求添加节点。详见[通信说明](../skills/loop-anything-platform/references/communication.md)。
