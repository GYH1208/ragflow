# 人事行政问答 Pi 一期的本地评测

实现位于隔离分支。仓库的默认配置不会启动 Pi，启用 Pi 需在测试 API 进程中同时设置开关、租户 ID 和助手 ID。评测脚本为子进程生成测试配置和合成问答，退出时停止本地服务。

## 复跑

使用项目的 Python 3.13 环境和 `agent/hr_pi/.nvmrc` 指定的 Node。执行以下命令前，选一个尚不存在的输出路径。

```bash
(cd agent/hr_pi && npm ci && npm test)
python -m test.evaluation.hr_pi.run --provider fixture --output /tmp/hr-pi-fixture.jsonl
python -m test.evaluation.hr_pi.summarize /tmp/hr-pi-fixture.jsonl
```

真实模型对照使用 `--provider configured`，由测试环境提供已批准的模型端点和凭据。回放在进程中切换基线与候选，使用合成材料与回环 MCP 服务，记录首次有效答复和完整答复的耗时。独立报告列出具体用例、评分方法和局限。[回放报告](../reports/2026-12-12-hr-pi-evaluation.md)

## 进程配置

| 进程 | 变量 | 用途 |
| --- | --- | --- |
| 测试 Python API | `HR_PI_ENABLED`、`HR_PI_TENANT_ID`、`HR_PI_DIALOG_ID` | 开关必须为 `1` 且两个 ID 均与实际助手完全相同。新环境不填写这三个值时走原链路。 |
| Python 与 Node | `HR_PI_SECRET` | 两个本地进程间共享的随机认证密钥，经服务环境注入。 |
| Python | `HR_PI_URL`、`HR_PI_TIMEOUT_SECONDS` | 回环服务地址，默认 `http://127.0.0.1:17943`。意图判断和后续 MCP 调用默认共用 17 秒，配置值限制在 0.1 到 30 秒。 |
| Node | `HR_PI_DECISION_TIMEOUT_SECONDS` | 单次 Pi 判断意图默认最多等待 12 秒，接受 0.1 到 30 秒。这个上限同时用于模型请求，模型不自动重试。 |
| Python | `HR_PI_MCP_URL`、`HR_PI_MCP_TOKEN` | 私有测试 MCP 端点和助手范围的检索凭据。使用 RAGFlow MCP 的 `--mode=host` 接受每个请求的凭据。带已有 API 凭据的入口沿用其作用域。WorkBuddy 和 API Key 共存时，用 `HR_PI_WORKBUDDY_MCP_URL` 指向独立的 WorkBuddy 认证 MCP 进程。 |
| Node | `HR_PI_PORT`、`HR_PI_MODEL`、`HR_PI_MODEL_BASE_URL`、`HR_PI_MODEL_API_KEY` | 仅监听回环地址。使用与该助手一致的 OpenAI 兼容模型端点和模型 ID。Qwen 决策关闭思考输出。 |

Python 在请求 Pi 前记下截止时间。比如意图判断用去 12 秒，检索和工具调用合计还剩约 5 秒。每一步完成后立即继续，后续工具不会重新获得 17 秒。MCP 客户端每次等待下一段响应最多 7 秒，连接、写入、等待连接池各自仍限 5 秒。任何一步都受剩余总时间约束。最终答案生成单独计时。若 Pi 判断失败且还剩超过 0.1 秒，Python 只尝试按原问题精确匹配 FAQ。等待时间用尽、工具失败或无法精确匹配时，返回对应提示。

评测脚本继承环境设置，显式配置优先于默认值。若 Python 的上限更短，它可能先取消请求。评测客户端的 30 秒总时限和模型的 768 个决策输出 token 上限独立生效。各组实际调用过的接口和本地检索范围见[评测接口清单](../reports/2026-12-12-hr-pi-stability.md#评测接口清单)。

Node 侧使用 Pi 的 `Agent` 核心包，每轮新建内存 Agent，仅返回结构化意图和 MCP 工具参数。Python 用官方 MCP 客户端执行工具，按真实 chunk、会话和来源组装回答。模型侧无文件、终端或渠道发送工具。已保存的消息、回复和引用由 RAGFlow 管理。

一期企微入口只用于员工私聊。每次从该员工与机器人的会话加载历史，按入站请求返回答案和配图。企微发送 PDF 配图仍遵循助手和渠道的两个既有开关。验收在本地企微协议环境中使用虚拟员工，核对收信、图片字节、重投和回复目的地。嵌入式入口签发匿名会话凭据，旧的未绑定嵌入会话首次使用试点时重新建立上下文。Go API 为独立实现，本期接入点位于实际运行人事问答的 Python 服务。

在独立测试环境注入上述变量后，可从 `agent/hr_pi` 目录运行 `npm start`，再启动该环境的 Python API。关闭 `HR_PI_ENABLED` 会停止新的 Pi 决策。保留两个目标 ID 可使目标助手在回退后继续按发言人过滤历史、按会话凭据校验归属。企微有稳定业务消息 ID 时可去重；外部平台已接收但尚未确认的发送结果需在测试机器人中核对。

图片沿用各入口的交付格式。企微在图块与当前文档匹配并满足渠道开关后发图。OpenAI 兼容接口的调用方需传 `extra_body.reference=true` 才能收到含 `image_id` 的来源；默认响应仅包含文字说明。

## 持久化与并发验证

隔离的 MySQL 5.7.44 和 Valkey 8.1.8 实例验证了跨事件循环的会话锁、真实事务行锁、并发提交顺序、重复投递幂等，以及流式中断后释放租约且不写入半条回复。企微合成群会话覆盖了两名发言人同时提问、旧请求晚到、同一人按顺序续问和引用归属。嵌入式使用同一凭据重试只增加一轮。测试结束后临时容器和数据已删除。本机不支持 MySQL 8.0.39 镜像要求的 x86-64-v2 指令集，未在该版本复测。

单聊验收的样本、答案与证据评分及协议实收回执见[私聊扩大评测](../reports/2026-12-12-hr-pi-private-evaluation.md)。

另行对比既有 SDK 会话测试文件。当前分支与原提交均为 6 项通过、31 项失败，主要涉及旧版路由测试的 Quart 替身和已有生成参数断言。四类入口的本次验证采用实际 Quart 路由、渠道处理器和专用回归用例。
