# Agent Quota Clock · 订阅额度时钟

Windows 本地应用，展示 Codex 及 Antigravity 的 Gemini、Claude/GPT 用量、5 小时和每周剩余额度、倒计时与刷新预测。第一个节点依据服务端报告，后续 4/8 段视图假设每轮到期后立即启动下一窗口。页面会标出尚未确认的时间。

## v0.6.0 订阅设置

展开「数据源与设置」，可分别为 Codex、Gemini Models 和 Claude and GPT models 选择自动读取或手动指定时间，开关浏览器通知与到期心跳，复制 4 段或 8 段时间表。设置区默认折叠，窄屏按单列显示。

- 手动模式才显示时间基准控件。「假设现在 Ping」只在本地模拟起点。手动预测不会自动停用已授权的后台心跳。
- Codex 单独设置读取间隔，Antigravity 两组共用一次查询与同一间隔。将 Codex 切换为手动不会中断其他订阅的自动更新。
- 页面偏好保存在当前浏览器中。通知需授予权限并保持页面打开。复制的时间表会包含当前刷新时间，分享前请检查内容。

## 安装与连接

1. 准备 Windows x64、标准 64 位 CPython 3.11–3.14、可用的 Codex CLI 和浏览器。用官方 CLI 登录。Windows 只查找可执行文件，若只有命令包装器，请将 CODEX_CLI_PATH 指向可信的 codex.exe 绝对路径。
2. 将源码解压到个人可写目录。在自己的交互式终端运行 `start.bat`，也可以双击该文件。脚本创建项目专用 .venv，按哈希安装运行依赖并检查依赖关系。安装失败时检查源和网络，不要移除哈希校验。
3. 打开 http://127.0.0.1:8765/ 。输入启动窗口显示的 8 位配对码，5 分钟内仅可使用一次。需要新码时在启动窗口按回车。每分钟最多 5 次失败尝试。会话最长 12 小时，刷新页面须重新配对。
4. 断开连接只撤销当前页面会话，后台任务仍可能运行。按 Ctrl+C 退出服务。可用 `start.bat --no-browser --port 8766` 更换端口。请勿同时运行两份已启用心跳的服务。

默认只查询 Codex。轮询会调用已登录的客户端。真实模型请求、Antigravity 和 QQ 默认关闭。**心跳可能消耗额度**，确认分组、模型、每日上限和提示词后再手动开启。界面可按组关闭。熔断恢复不会返还已消耗的额度。

## 可选功能

### 到期心跳与刷新通知

心跳默认关闭。开启后，调度器每秒检查一次，已知窗口到期后默认缓冲 3 秒，再强制读取两次，间隔 3 秒。已有配置中的 graceSeconds 会保留。每次重读都会检查窗口状态和 7D 额度，发现窗口正在运行或周额度剩余不超过 5% 时取消发送。两个 Antigravity 分组并发读取时共享一次查询，下一轮确认重新读取。

校验新窗口后保存到期时间和已处理边界，重启后恢复发送间隔。浏览器与 QQ 仅根据可信的运行中窗口判断刷新，重置时间在 5 分钟内的微调不会重复通知。

### Antigravity

用已登录的 agy.exe，复制 `examples/antigravity.example.json` 到 `data/antigravity.json`，将顶层 enabled 改为 true，重启服务。可选 command 指定可信 agy.exe 绝对路径。两组默认只监控。建议在配对后逐组开启心跳。若手动编辑 heartbeat.enabled，true 仅初始化新状态，false 在重启时关闭，省略则保留经确认的页面选择。自定义 model 或 prompt 后先核对本机文件。不要写入机密信息。

### QQ

1. 复制 `examples/qq_notify.example.json` 到 `data/qq_notify.json`。填写自己的 appId。
2. 在 Windows 凭据管理器添加普通凭据。地址为 `AgentQuotaClock/QQ/<appId>`（替换尖括号及内容），用户名为同一个 appId，密码为机器人密钥。找不到对应项时才允许使用匹配的 QQ_APP_ID 和 QQ_CLIENT_SECRET 环境变量。应用忽略 JSON 中的明文密钥。
3. 查询授权填写 commandAllowlist。主动通知另填 pushAllowlist 和固定的 targetType、targetId。c2c 使用用户 OpenID，group 使用群 OpenID。通配符无效。授权群后群成员可能看到回复。若主动选择 learnTarget，需留空固定目标，上次同时有查询和推送权限的对象可以接收通知。
4. 将 enabled 改为 true。使用「帮助」「额度」「日程」查询，Antigravity 查询可加 ag 后缀。撤权时分别检查查询及推送名单。网关仅允许官方指定主机的安全连接，不跟随到其他主机发送机器人令牌。

## 升级与测试

新版使用单独的运行目录。停用旧服务后按示例重新配置，避免复制旧凭据、状态和日志。缺少新版授权记录的历史心跳开关不会自动恢复。旧客户端访问业务接口需改用配对后的会话，写请求还需同源 JSON。服务不支持直接对外部署。

在无真实配置的副本中使用以下命令。依赖检查工具需要联网，测试使用模拟客户端。

~~~bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install --only-binary=:all: --require-hashes -r requirements-dev.txt
.venv\Scripts\python.exe -m pip check
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -I tools/check_dependencies.py
~~~

前端交互测试使用 Node.js 22 或更高版本，执行 node tests/frontend.test.cjs。

参阅 [隐私说明](PRIVACY.md) 和 [安全说明](SECURITY.md)。请勿分享本地运行目录或任何真实配置。

## 许可证

本项目采用 [MIT 许可证](LICENSE)，版权归 VibeModel 所有。
