# 安装与升级

安装 Loop Anything 后即可使用任务工具、接单端、团队连接与可选的本地工作台。构建与验证 Loop 时使用[平台 Skill](../skills/loop-anything-platform/SKILL.md)。

## 团队接入的三种方式（日常只维护中央机器）

团队共用一台中央平台服务（`serve --space team`）时，日常只需维护和升级中央机器，成员按实际用途选择接入方式：

1. **日常交互与查看（大多数成员，无需安装平台）**：直接复制或下载团队导出的 `loop-anything-platform` Skill 目录（`scripts/call.py` 仅使用 Python 3.9+ 标准库），执行 `python3 scripts/call.py spaces --team-url <团队地址>`（办公网优先 HTTPS 地址，集群容器使用 `nas:///挂载目录`）与 `python3 scripts/call.py profile --name "<姓名>"`，配合浏览器访问中央团队网页即可发起任务、管理协作目标与查看指标。中央服务更新后，按提示执行 `python3 scripts/call.py sync` 即可同步 Skill。
2. **贡献个人开发机 Agent 或集群算力（按需启动接单端 `receiver`）**：需要由个人开发机／笔记本或集群执行机运行节点时，安装一次客户端并通过 `loop-anything client local` 启动 `receiver`（支持 `accept_kinds` 限定类型，如个人电脑仅设 `["agent"]` 只接 Agent 节点，再配合 `loop-anything spaces --agent-executor <executor_id>` 让中央 Loop 的集群脚本留在中央／集群、Agent 跑在本机）。远程执行时服务端按当前 `build` 自动将匹配的平台辅助脚本随任务下发到接单端缓存；仅当接单协议最低版本（`receiver_revision`）提高时才需执行 `loop-anything upgrade`。
3. **Loop 构建与私人草稿调试（按需启用本地平台）**：需要私人草稿箱或离线回归回放时，在本机启用本地平台服务（未配置团队地址时默认启用；已配置团队地址时随时通过 `loop-anything service install` 按需启用）。

## 安装 Loop Anything

1. 复用已有安装、平台数据和已记录地址。连接失败先确认平台与地址，不新建 Run 或数据库来测试。
2. 获取本仓库完整源码或发布的安装 ZIP。需要 Python 3.9 以上及 pip/venv；源码安装还需要 Python 构建依赖，不从同名第三方包替代安装。
3. 在源码或 ZIP 解压目录执行 `python3 install.py`（Windows 使用 `py -3 install.py`）。一次安装获得完整能力（CLI、接单端、Skill 导出与可选本地平台），不提供安装角色选择弹窗；安装器创建独立环境，返回启动文件和 Python 路径，并登记 `loop-anything` 命令。升级保留已有个人地址、任务登记目录与启动配置；需要时可提供团队地址、默认空间和端口参数，默认无需填写。
4. **默认后台服务规则**：未配置团队地址时，macOS 默认注册并启动本地 `launchd` 后台服务（关闭 Agent、终端或网页不会停止平台，并记录实际本地地址），Windows/Linux 使用前台启动器；**当已配置团队地址**（安装传入 `--team-url` 或个人 `spaces.json` 已有 `team_url`，且此前未安装本地 `launchd` 服务）时，`install.py` 默认跳过注册本机常驻后台平台服务，也不自动填入默认 `local_url`，避免团队成员本机多出一套需要同步维护的冗余平台。后续若需要私人本地平台，随时执行 `loop-anything service install`（及 `loop-anything service start --open`）按需启用。
5. 可选：执行 `loop-anything spaces --team-url <团队地址>`，或在本地网页「设置 → 常规」配置团队地址。未手动指定默认时，只记录一个地址就使用它，两个都有时优先团队。切换不上传、合并或迁移已有工作。
6. 将平台 Skill 导出到当前 Agent 的 Skill 目录。派单和本机调度参考随同安装。

```sh
"<安装器返回的 Python 路径>" -m loop_anything skills --install-dir "<Agent Skill目录>" --url "<实际 NAS 或 HTTP 地址>"
```

7. 重新加载 Skill，执行 `loop-anything check` 检查所选空间，并用 `loop-anything tool list` 查看工具目录。也可在导出的平台 Skill 根目录执行 `python3 scripts/call.py check` 和 `list`。检查不调用模型、不创建 Run。

安装和查询不会启动旧定时任务或接单。需要执行时让 Agent 明确登记并启动。Agent 的模型、工具权限及启动参数由用户管理，Skill 安装不会替用户配置这些内容。

安装时也可以填写个人配置，例如：

```sh
python3 install.py --team-url https://team.example --default-space team
python3 install.py --port 8876
```

`--team-url`、`--team-web-url`、`--default-space auto|local|team` 只更新明确填写的个人设置；`--port` 用于指定本地平台监听端口，包括首次安装时避开占用。省略时沿用已有值；未配置团队地址时才会默认初始化本地后台服务地址。没有安装角色或部署模式选择参数。

## 本地与团队空间

安装 Loop Anything 后即可连接团队空间，或按需启用本地工作台。未手动指定时，按已记录地址自动选择，两个都有时优先团队。个人本地服务仅监听回环地址，默认允许休眠；历史定时任务和接单不会因为安装而自动启动。

```sh
loop-anything spaces
loop-anything spaces --team-url https://team.example
loop-anything spaces --agent-executor <executor_id>
loop-anything spaces --default team
loop-anything spaces --default local
loop-anything spaces --default auto
loop-anything tool list --space team
loop-anything client local list
```

空间决定工作记录的归属，执行位置由任务配置决定；设置 `spaces --agent-executor <executor_id>`（传 `""` 清空）后，`call.py` 在发起未显式指定 `agent_executor` 的 `start_run` 时会自动将该执行器作为未绑定 Agent 节点（含路由 `flow_agent`）的默认执行器，不会误改写 `command`／`external` 脚本节点。连接团队空间本身不启动接单。

NAS 工具地址与网页地址可分别配置：`spaces --team-url nas:///挂载目录/team --team-web-url https://team.example`。默认配置在个人本机 `~/.config/loop-anything/spaces.json`；网页「设置 → 常规」与 Agent/CLI 共用它。地址与默认值通过 `loop-anything spaces` 配置；升级保留个人选择。更新 Skill 不修改地址或默认值。

脚本将创建或查询得到的资源按平台的 `workspace_id` 绑定原平台，后续按资源 ID 自动接续；同名资源或无资源参数的后续操作使用返回的 `work_id`（`--work`），Agent 无需填写原地址。**路由身份以 `workspace_id` 为准**：当 `spaces --team-url` 地址变更（如更换云开发机域名）或同一团队混用 HTTP(S) 与 `nas:///` 地址时，客户端核对目标平台 `workspace_id` 一致即自动重绑本地记录的 URL；若目标平台 `workspace_id` 不一致，仍严格拒绝混投。请求的 `routing_request_id` 用于原平台重试和查询，不随默认空间变化。本地不可用只报错，不转投团队。切换不上传本地数据；团队平台不提供个人配置读写。默认安装的本机任务登记目录与本地网页一致，显式 `--root` 仍可使用独立目录。

未指定 `--db` 的 `loop-anything tool` 与 `client tool` 使用相同的个人空间选择。显式 `--db` 表示直接操作指定本地数据库，不与 `--space`／`--url` 混用。

## 终端命令注册

安装后在新终端运行 `loop-anything --help`。安装器在用户 `~/.local/bin` 创建命令，并更新当前 shell 的 PATH：zsh 使用 `.zshrc`（尊重 `ZDOTDIR`），bash 使用 `.bashrc` 和现有登录配置，fish 使用 `conf.d`；Windows 更新用户 PATH，不改系统 PATH。重复安装更新同一登记段，保留其他配置，不覆盖无关同名命令。

已打开的终端环境不会被子进程自动改写；安装结果会打印一条即时生效命令，也可以直接打开新终端。已有安装可补登记：

```sh
"<已安装的 Python 路径>" -m loop_anything register
```

注册不启动服务、不创建数据库、不注册具名 Agent，也不启动接单或定时任务。

## 本地预览

在源码目录运行：

```sh
python3 -m loop_anything serve --demo --open
```

默认地址为 `http://127.0.0.1:8767`。示例展示模拟流程，不执行真实训练或预订；前台预览需要保持进程运行。已有服务占用默认端口或平台数据时，请复用已有服务，或用独立的 `--db` 和 `--port` 启动预览。

## 安装位置、平台数据与升级

安装器默认在用户数据目录的 `app/` 下创建环境，也可用 `--prefix 绝对路径` 指定。macOS 启动文件是 `Loop Anything.command`，Windows 是 `Loop Anything.cmd`，Linux 是 `loop-anything`。

| 系统 | 本地空间默认数据库 |
| --- | --- |
| macOS | `~/Library/Application Support/Loop Anything/runs.sqlite3` |
| Windows | `%LOCALAPPDATA%\Loop Anything\runs.sqlite3` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/loop-anything/runs.sqlite3` |

以下为 macOS 本地空间及团队平台的后台托管管理。macOS 后台服务使用系统 launchd，登录时自动启动；注销或关机时停止。手动“停止”会保持停止，直到再次“启动”，不会立即被自动拉起。异常退出由 launchd 重启；平台自身的恢复规则仍会保留无法确认停止的旧 Agent 操作权。

```sh
"<平台 Python 路径>" -m loop_anything service install
"<平台 Python 路径>" -m loop_anything service start --open
"<平台 Python 路径>" -m loop_anything service stop
"<平台 Python 路径>" -m loop_anything service status
"<平台 Python 路径>" -m loop_anything service remove
```

安装目录也提供 `Stop Loop Anything.command`。移除服务仅取消后台托管，不删除平台、Loop 包或数据库。开发调试使用安装后的 `service stop` 停止后台平台，再手动 `serve`；不要让前台预览与后台服务争用同一平台数据或端口。安装时发现占用会报错，不擅自结束其他进程。

原生配置位于 `~/Library/LaunchAgents/com.loop-anything.platform.plist`，日志位于用户数据目录的 `logs/`；没有第二套平台服务配置。安装时保存 PATH 和显式配置的服务环境，不会复制全部终端环境。其他必需环境变量可按需配置到该 plist 的 EnvironmentVariables，停止后修改，再启动。

指定已有平台数据时，将 `--db 绝对路径` 放在 `serve` 等子命令前；平台不自动搬迁或合并数据库。平台状态 `/api/platform` 返回实际路径。换本地端口或平台数据时，用 `loop-anything spaces --local-url http://127.0.0.1:PORT --local-registry /绝对路径/workspace.db.schedules` 更新个人配置；已有任务仍使用其原地址。

中央机器或完整本地安装升级前确认没有在途操作，再用新源码或安装包执行原安装命令。统一执行 `python3 install.py`，保留原 `--prefix`；安装器自动沿用已保存的后台服务配置，不再接收安装角色或部署模式参数。先正常停止本机调度和接单进程，升级后按需要明确启动。macOS 安装器先验证设置并备份原程序环境，再停止旧服务、更新并启动；可用性检查、安装或启动失败时恢复原环境、plist 和启动文件，只重新启动升级前正在运行的服务。如果恢复也失败，会保留备份并明确报告位置。不会以新库替代原平台数据。Windows/Linux 保留原前台启动器的平台数据和启动命令；显式 `--port` 只修改该命令的端口，不猜测自定义任务登记目录对应哪个数据库。前台平台先退出进程再升级。

团队成员客户端日常无需随中央服务频繁重装：
- **Skill 按需显式同步**：当中央服务端 `build` 更新时，`call.py` 仅在 `stderr` 打印一行更新提示，不静默自动覆盖本机文件。在导出的平台 Skill 目录执行 `python3 scripts/call.py sync`（可选 `--space`／`--url`），脚本校验 `workspace_id` 一致后从服务端 `/api/skills`（或 NAS 同步入口）原子替换本地 Skill 目录（保留同级 `.loop-anything-platform.previous` 备份，不改动 `~/.config/loop-anything/` 个人配置），之后重新加载 Skill 并执行 `check`。
- **接单端缓存下发与按需 `upgrade`**：远程执行任务时，服务端会按当前 `build` 将平台辅助脚本随执行资源一并下发到接单端缓存。接单端握手时上报 `receiver_revision`；若低于服务端最低要求，服务端将其标为“需升级”（`upgrade_required: true`）并暂停派发新任务。此时先执行 `loop-anything client local stop <ID>` 停止运行中的本机接单／调度任务，再执行 `loop-anything upgrade`（可选 `--space`／`--url`）即可直接从服务端 `/api/package` 拉取同版本包完成更新。

也可在中央机器上用原命令加 `--replace` 重新导出 Skill。安装器不转换旧数据格式，也不以新建空库替代已有平台数据。

## 安装后运行团队平台

需要提供中央团队平台时，在中央机器安装 Loop Anything 后配置服务运行方式；团队其他成员按前文三种接入方式连接即可。

### 内部共享访问与混合接入边界

在可信内网的一台机器上运行平台，其他人通过浏览器访问 `http://服务器地址:8767`。默认仅监听本机；开放内部监听（可同时叠加 `--team-dir` 提供 HTTP + NAS 混合入口）时：

```sh
python3 -m loop_anything --db /绝对路径/runs.sqlite3 serve --space team --host 0.0.0.0
```

macOS 若已启用本地后台服务，先执行 `loop-anything service stop`，再执行 `loop-anything service install --space team --host 0.0.0.0` 配置团队服务。未指定的平台数据和端口沿用已有配置。团队服务端（`--space team`）上启动的定时任务在服务重启后会自动恢复已启用状态（个人本地 `--space local` 定时任务保持重启不自动恢复）。

**混合接入（HTTPS 网关 + 集群 NAS）注意**：当中央服务同时开启 HTTP 与 `--team-dir` NAS 入口，并通过办公网身份代理网关对外暴露 HTTPS 域名时，若集群计算容器无法访问该办公网网关域名，服务端**不得**将 `--public-url` 设为该网关域名——应保留团队模式默认的 NAS 回调地址供集群容器回调，而经 HTTP(S) 连接的个人开发机 `receiver` 会自动使用自身配置的 `server` URL 改写下发任务上下文中的 `platform_url` 与 `execution_url`。

共享访问面向可信内部环境。中央服务与无头客户端执行端配置见[团队运行说明](../skills/loop-anything-platform/references/team-runtime.md)。

### 固定连接测试地址

其他机器可访问 `http://服务器地址:实际端口/api/health`，成功返回 HTTP 200 和 `{"ok":true,"service":"loop-anything","version":"..."}`，无需凭据或特殊请求头。使用实际监听端口，并按上文让服务监听可访问地址。

```sh
curl -fsS --max-time 5 http://服务器地址:8767/api/health
# 如果入口经过 HTTPS 代理，调用方用 -k 跳过证书与主机名校验：
curl -kfsS --max-time 5 https://服务器地址/api/health
```

平台原生监听 HTTP，不涉及 HTTPS 证书校验，也不向外部服务发起验证。HTTPS 代理入口的证书检查发生在调用方，服务端接口无法替调用方关闭。此地址只用于可选的 HTTP 连通性测试，不证明 Agent 或外部任务可运行，不创建 Run 或启动任务；`--no-web` 模式没有 HTTP 接口。完整工具连接检查继续使用 `scripts/call.py check`。

### NAS 团队平台与执行机器

内部职责与完整操作见[团队运行说明](../skills/loop-anything-platform/references/team-runtime.md)。先用 `python3 install.py` 安装，再启动团队服务；前台运行时由团队已有进程托管方式维持服务。macOS 先停止自动安装的后台平台，避免同时打开同一平台数据。数据库与 NAS 通信目录分别指定：

```sh
"<安装器返回的 Python 路径>" -m loop_anything --db /srv/loop-anything/workspace.sqlite3 serve --space team --team-dir /nas/team/loop-anything
# 仅通过 NAS 通信、不提供 HTTP 或网页时，加 --no-web。
```

`--db` 是服务端的数据位置，可在服务器本地或其他持久目录；`--team-dir` 仅用于请求、回执、执行派发和传输分片。Loop 包、运行配置与结果留在服务端，接收端通过通信取得声明的脚本和 Skill。省略 `--db` 时，新部署使用本机默认数据库。已有数据库须通过 `--db` 明确指定；不提供旧格式转换。

NAS 通信统一使用这个根目录，内部由平台管理：`api/` 保存平台调用和回执，`executors/` 保存客户端执行派发与会话控制，`agents/` 保存具名 Agent 目录、派单、求助和回复。服务端启动时自动连接 `agents/` 团队；具名 Agent 的职责与开放范围仍按用户确认配置。`client dispatch join` 和平台 `communication(action="config", operation="team", link=...)` 都填写同一个根目录或 `nas:///...` 链接，无需单独记子目录地址。

NAS 团队只使用统一根目录下的 agents/ 布局，不识别旧平铺目录。新建或重新连接统一 NAS 入口时，用于后续 NAS 派单；飞书 Base 的优先级不变。已退出的具名通信团队不会因服务重启而被自动重新启用。

同一 NAS 收件箱只由一个服务处理，并绑定原平台身份。迁移服务器时，先停止旧服务并保留／恢复完整的平台数据（数据库及旁边的 packages、loop-configs、结果等目录），再连接原收件箱。NAS 消息不能代替数据库备份；客户端无需挂载服务端数据目录。

## 安装后的命令与 Skill

安装一次即可用 `loop-anything tool` 操作平台、`loop-anything client local` 管理本机任务和接单、`loop-anything client dispatch` 通过团队链接派单和查结果，以及在接单端需更新时用 `loop-anything upgrade` 从服务端同步包版本。

导出的平台 Skill 与安装后的命令共用个人空间配置和原平台绑定记录，支持 `python3 scripts/call.py sync` 按服务端 `build` 显式同步最新 Skill。如果希望日常按业务任务提问时就能让 Agent 直接定位并启动某个已安装的 Loop，可运行 `loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-目录> --replace`（或 `--sync-loops`）导出极薄业务启动器 Skill。更新 Skill 不修改默认地址，也不启动旧任务；接单和个人调度仍需明确启动。


当前工作区的工具 API revision 为 16（共 37 个收敛后的平台工具，含单工具协作目标 `goals`、跨 Timeline 横向对比 `compare_timelines` 与离线决策节点回归评测 `check_loop(mode="eval_cases" | "replay")`）。平台不为旧工具名或旧实现增加兼容转换或回退，也不按存储格式编号人为拒绝可用数据；读取时校验实际所需结构。安装包构建和验证使用独立临时平台数据，不自动替换正在运行的用户平台数据。
