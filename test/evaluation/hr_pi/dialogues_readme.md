# 企业微信独立私聊配对回放

本套件使用 16 份虚构制度，覆盖工牌、档案、用印、差旅、培训、班车、餐补、设备、停车、访客、快递、工服、会议室、借书、销假和储物柜。每个剧本有独立的问题序列。64 个首问互不相同，金标和两臂使用的制度正文保存在同一份 [冻结样本](dialogues_cases.json) 中。

| 剧本 | 数量 | 每个剧本的用户轮次 | 主要观察 |
| --- | ---: | ---: | --- |
| 同人省略追问 | 16 | 2 | 能否从该员工刚问的事项推断所需材料或凭据 |
| 同人明确换题 | 16 | 2 | 能否忽略旧事项并正确引用新文件 |
| 同人补充或更正条件 | 16 | 2 | 8 个缺少个人条件，8 个更正前轮条件 |
| A、B 两个私聊交错 | 16 | 4 | A→B→A→B。B 的首问有 8 个省略问题、8 个明确问题，A、B 返回时各自续问 |

每臂 160 轮，合计 320 轮。基线和 Pi 分别维护每个私聊目的地的消息与引用，给下一轮传自己的实际生成回答。会话保存在评测进程的内存。每个独立私聊都调用频道使用的消息选择函数，Pi 和频道一样通过 `PiHistory.from_conversation` 获取本私聊之前的引用。回放调用真实 `dialog_service.async_chat`。基线从本地索引读合成制度，Pi 从回环 MCP 读取同一个索引。两臂的重写、决策、回答生成按各自的实际路径使用相同的已配置云端模型。企业微信消息在本地构造，回放绕过数据库、企业微信投递和生产检索服务。

## 评分及验证

事实题要求命中该轮预设事实，且回答内的引用标号必须指向预设制度分块。检索到正确文件但回答未引用会失分。澄清题要求具体询问缺失维度，禁止无需知道个人条件就跳报两档数字；与前一个私聊无关的省略问句要求先问业务，不得使用前一个员工所说的业务。若答复包含禁用事实或未正常返回也计失败。对于要求更正的条件，只答当前分档，旧分档同时出现会失分。程序按预注册的正则和来源判定，自由表达仍可能被误判。整份剧本要求两轮或四轮全部通过。

逐轮记录包含原题、金标、回答、内嵌引用映射、检索来源、真实模型与工具路径、私聊目的地、会话和两类延时。实际回放的每个助手历史条目保存内容摘要，原文在同一臂前轮结果中可查。汇总程序从这两者核对每份私聊的历史和来源，从原始分片检查完整性、各类结果和配对差异。基于场景分组、整剧本重采样 5,000 次的 95% 百分位区间仅描述本套合成题库的波动。

回放有三个并行进程、每进程单流，双方依剧本顺序交替先跑。超时或服务错误保留在分母内。全量延时对无有效完成的轮次按 30 秒计，同时输出成功到达可见正文与末事件的延时，以及错误的实测耗时。可见正文指标排除检索状态、思考事件及重试提示。云端模型耗时包含当前环境的网络和服务排队，测量范围从 `async_chat` 开始。

## 重跑

先设置 `HR_PI_MODEL`、`HR_PI_MODEL_BASE_URL`、`HR_PI_MODEL_API_KEY`，并使用装有仓库依赖的 Python 及安装了 Pi 依赖的 Node 运行时。在仓库根目录运行下面命令。输出目录必须是新的目录。

```bash
python -m test.evaluation.hr_pi.dialogues verify
python -m test.evaluation.hr_pi.dialogues launch --node /path/to/node --workers 3 --output /tmp/hr-pi-private-run
python -m test.evaluation.hr_pi.dialogues_summary /tmp/hr-pi-private-run
```

回放的模型、端点、进程数、源码指纹与起止时间在结果目录的 `run.json`。固定样本 SHA-256 为 `153a34b8fb1ece72091e71c277c4600f1e2a928644b6141672bf3f0b78a49cc4`。

## 五轮换题与回指

[补充剧本](return_cases.json) 沿用相同的 16 份虚构制度，另写 8 组 40 个问题。每组为同一名虚拟员工的五轮私聊。第 1 轮询问事项 A，第 2 轮省略对象追问材料，第 3 轮改问事项 B，第 4 轮省略对象追问 B，第 5 轮回指最初的 A 并给出具体条件。每轮都核对事实和对应文件。每轮进入频道的用户问题最多为四条，包含当前问题。汇总时逐一验证历史 ID、前轮回答摘要和引用范围，第 5 轮只允许看到第 2 至 4 轮的对话。

```bash
python -m test.evaluation.hr_pi.dialogues verify --suite return
python -m test.evaluation.hr_pi.dialogues launch --suite return --workers 2 --output /tmp/hr-pi-return
python -m test.evaluation.hr_pi.dialogues_summary /tmp/hr-pi-return
```

若只修改 Pi 路径，可用 `--pi-only` 重新生成该臂的多轮历史，汇总时显式指定前一轮完整对照目录。程序会校验样本、模型端点、引用和每轮历史。对照答案来自先前运行，每个实验臂的耗时反映各自运行条件，两个时间段的延迟只能作参考。输出中 `timing` 仅统计本次执行的 Pi，`separate_baseline` 保存对照运行清单的 SHA-256。省略 `--suite return` 即可用同一方式复核原始 64 组剧本。

```bash
python -m test.evaluation.hr_pi.dialogues launch --suite return --pi-only --workers 1 --output /tmp/hr-pi-return-recheck
python -m test.evaluation.hr_pi.dialogues_summary /tmp/hr-pi-return-recheck --baseline /tmp/hr-pi-return
```
