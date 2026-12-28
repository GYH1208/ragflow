# 人事行政问答 Pi 会话按消息存储实施计划 · Implementation Plan

> **For agentic workers** · **REQUIRED SUB-SKILL**
>
> Use `superpowers:subagent-driven-development` or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal**　让企微每轮问答只写本轮增量，能从任意一条回答查回原问题、引用、生成结果和企微文本回执，长会话不再因累计历史触发整行写入超限。

**Architecture**　复用 `conversation`，新增全体会话共享的 `conversation_message` 和 `conversation_reference` 两张表。每条消息有独立主键，同轮共用 `turn_id`，回答用 `reply_to_id` 指向问题，引用用 `answer_message_id` 指向回答。以会话为单位预迁移、核对和切换，每个时刻只允许一种存储格式承接在线写入。

**Tech Stack**　Python 3.10+、Peewee、MySQL/InnoDB、Quart、asyncio、pytest、uv。沿用现有 Pi SDK、MCP 和企微协议。

**Spec**　[本计划的数据模型与约束](#数据模型与约束) · [Pi 身份、历史窗口和故障行为](../specs/2026-12-12-hr-qa-pi-mcp-design.md) · 基线 `d0523456f`，2026-12-15。本文是待实施方案，文中的新字段、命令和测试均随相应任务交付。

## Global Constraints · 实施边界

- 首批仅覆盖 `ch.channel_id == "wecom"` 且 `hr_pi_service.is_target(dia)` 的人事行政问答，先单聊，再验证群聊。网页、嵌入、`API4Conversation`、其他助手和其他渠道维持原有存储。
- 保留租户、助手、机器人绑定、会话和可信发言人校验。`HR_PI_ENABLED` 只控制模型路径，切换 Pi 时已迁移的会话继续读写新表。
- 历史窗口沿用含当前问题最多 4 条用户消息、2048 token、可靠时间相隔超过 30 分钟切断主题的规则。旧回答不能充当新的制度依据。
- 保留 `CHANNEL_CLAIM_SECONDS = 300`、同一发言人按顺序处理、先持久化再发最终文本、取消后释放占用的行为。事务中不得等待模型、MCP 或企微网络调用。
- 以本次排查的 `max_allowed_packet = 4 MiB` 复现，发布前重新核对全局值和应用会话值。容量验收覆盖 SQL 转义开销。迁移期间保留现有私聊滚动归档。
- 本次新增的日志、指标、测试样本和迁移报告不含聊天正文、姓名、凭据、下载地址或原始企微标识。原文仅保留在原权限范围内的数据存储中。

## Review Focus · 重点复核

1. 两名群成员交错提问，同一业务事件换请求 ID 重投，仍各自只见本人历史，每个事件只计一次。任务 3、4。
2. 生成已落库，企微超时或附件失败，保留文本回执的真实状态，重投不重复发答案。任务 5。
3. 一条引用本身超过 4 MiB，或包含大量引号、反斜杠、中文，往返内容与次序保持一致。任务 2、9。
4. 老归档缺 ID、时间、发言人，或回填时发生新提问和归档，不错配、不漏计，不把旧记录当作新确认。任务 6、7。
5. 切换后已产生新问答，再回滚或删除会话，不能读回过期快照、复活已删记录或再次回复。任务 7、8、9。

---

## 数据模型与约束

### 起点与范围

现有 `ConversationService` 在一行 JSON 中保存消息与引用。`_page_private_history` 在符合条件的私聊中保留最近四轮，把更早内容写进同表的归档行。它缓解了长对话的问题，单次更新仍需序列化活跃窗口。`release_channel_turn` 可以将 `sending` 转为 `finished`，这个字段本身无法证明企微已确认文本。

**建议采用三张业务表，所有会话共用。** 暂不按用户、日期或每个会话建物理分表。第一个版本只解决增量写入、准确关联和可排查性，后续按实际行数、查询耗时和磁盘增长决定是否分区。

| 表 | 关键字段和用途 | 约束与索引 |
| --- | --- | --- |
| `conversation` | 保留 `id / dialog_id / user_id / name`。新增 `storage_mode` 默认 `legacy`、`next_turn_seq` 默认 1、可空 `archive_parent_id` 标识核实过的旧归档。原 JSON 在切换后只读保留 | 主键沿用。索引 `(dialog_id, archive_parent_id)`。新表路径仅取路由和元数据列 |
| `conversation_message` | `id`、`conversation_id`、`turn_id`、`turn_seq`、`role`、`reply_to_id`、`actor_key`、`business_key`、`content`、`event_at`。问题行另存执行状态、租约和尝试次数，回答行另存结果、引用和发送状态 | 唯一 `(conversation_id, turn_id, role)`、`(conversation_id, turn_seq, role)`、`(conversation_id, actor_key, business_key)`。历史索引 `(conversation_id, actor_key, role, turn_seq)`，统计索引 `(conversation_id, role, event_at)`，索引 `reply_to_id` |
| `conversation_reference` | `id`、`answer_message_id`、`kind`、`ordinal`、`part_no`、`part_count`、`payload`、`sha256`。分别保存每个 chunk、文档汇总、其他元数据及实际使用的证据 | 唯一 `(answer_message_id, kind, ordinal, part_no)`。按回答取数，按原下标和分片号重组，保留引用标记的顺序 |

新主键和关联键采用 32 位字符串，序号使用 BIGINT，`event_at` 为可空的 UTC 毫秒，独立于 ORM 写入时间。`actor_key` 是可信身份元组的稳定摘要，`business_key` 仅在用户行有稳定业务 ID 时填写。两者用无歧义的 UTF-8 JSON 数组编码后做 SHA-256，身份元组含租户、助手、机器人和发送者。私聊与群聊再按 `conversation_id` 隔离。企微 `req_id` 仅用于匹配本次回包，`arrival:` 回退值不提供跨请求去重保证。

### 一轮问答怎样关联

以下短 ID 仅作示意。会话 C1 里的第 42 轮先产生 M1，完成生成后再写 M2。若生成中断，只留下带状态的 M1。

| 消息主键 | conversation_id | turn_seq | turn_id | role | reply_to_id | 内容 |
| --- | --- | --- | --- | --- | --- | --- |
| M1 | C1 | 42 | T42 | user | NULL | 年假怎么申请？ |
| M2 | C1 | 42 | T42 | assistant | M1 | 在考勤系统提交申请。 |

引用 R1、R2 的 `answer_message_id` 均为 M2。查询时从问题出发做左连接，保留没有回答的问题。列表分页完成后批量读取该页回答的引用，避免一条回答因多条引用被重复计数。以下查询只用于已校验租户、助手、会话和主体权限的服务内部。

```sql
SELECT q.turn_seq, q.turn_id, q.id AS question_id, q.run_state,
       a.id AS answer_id, a.result_kind, a.delivery_state, a.acked_at
FROM conversation_message AS q
LEFT JOIN conversation_message AS a
  ON a.reply_to_id = q.id AND a.conversation_id = q.conversation_id
 AND a.turn_id = q.turn_id AND a.actor_key = q.actor_key AND a.role = 'assistant'
WHERE q.conversation_id = %s AND q.actor_key = %s AND q.role = 'user'
  AND q.turn_seq < %s
ORDER BY q.turn_seq DESC
LIMIT 50
```

每轮至多一个正式回答。重试接管同一个问题并递增 `attempt_no`，用新 `claim_id` 防止旧任务提交。恢复旧对话时保留能验证的轮次关系。问答间禁止按相邻位置、文本相似度或时间差猜配。

### 状态和排障口径

| 维度 | 提议字段与值 | 判断依据 |
| --- | --- | --- |
| 问题执行 | `run_state` 取 `waiting / running / sending / finished / failed / interrupted / legacy_unknown`，另存 `claim_id / claim_until / attempt_no / failure_stage / error_code` | 提问已入库但无回答时，可分辨排队、生成失败、中断或历史未知。`finished` 只代表处理结束 |
| 回答结果 | `result_kind` 取 `answered / clarify / insufficient / system_error / unknown` | 使用最终处理分支的结构化结果。中间检索曾失败、后续补查成功时按最终回答归类 |
| 最终文本 | `delivery_state` 取 `pending / acknowledged / rejected / unknown / legacy_unknown`，另存 `send_attempt_id / acked_at / delivery_error_code` | 保存回答后进入待确认。仅明确成功回执算企微已接收，无法据此判断员工已读。明确拒绝、回执丢失和历史缺少证据分列 |
| 引用及附件 | `reference_state` 取 `none / complete / omitted`，`attachment_state` 取 `none / pending / sent / failed / unknown` | 无引用、降级丢弃引用、图片失败分别计数，独立于文本结果 |

排障报表分列“无已保存回答”“有回答但平台拒绝”“发送结果未知”“平台已确认”。对已确认的答复再按正常、澄清、依据不足、系统错误提示细分。历史 `finished` 且缺回执的记录计入历史未知，不能据此得出当时用户没收到回复。

## 实施顺序与文件分工

| 阶段 | 任务 | 交付给下一阶段的结果 |
| --- | --- | --- |
| 存储基础 | 1–3 | 可重复升级的数据库、按轮去重与并发测试、超大引用往返验证 |
| 渠道接入 | 4–5 | 现有历史格式可用，能分别核实生成、文本确认和附件结果 |
| 迁移准备 | 6–8 | 历史核对报告、单会话切换工具、混合存储期间的报表和删除测试 |
| 发布验收 | 9 | 一万轮压测记录、回退演练、[迁移与上线操作单](#迁移与上线操作单) |

**预发布验收通过前，线上会话保持 `legacy`。** 下方每项任务对应一次独立提交。

| 模块 | 责任边界 |
| --- | --- |
| `api/db/db_models.py`、`api/db/channel_storage_migration.py` | 表结构、增量 DDL、索引及旧库升级检查 |
| `api/db/services/channel_reference_store.py` | 引用序列化、分片、校验、证据补写 |
| `api/db/services/channel_turn_store.py`、`api/db/services/channel_turn_history.py` | 领取与结束一轮、状态更新、按人查最近历史及兼容投影 |
| `api/db/services/conversation_service.py`、`api/channels/bootstrap.py` | 根据持久化模式路由、校验主体、保留旧调用方契约 |
| `api/channels/core/base.py`、`api/channels/wecom/channel.py` | 区分文本回执与附件结果 |
| `api/db/services/channel_history_import.py`、`tools/scripts/migrate_channel_history.py` | 旧记录转换、预演、批量回填、核对和原子切换 |
| `api/db/services/chat_analytics_service.py`、`api/db/joint_services/user_account_service.py` | 统计按权威来源取数、账号删除时清理完整会话 |
| `test/integration/channel_storage/`、`docs/guides/hr-pi-conversation-storage.md` | 隔离 MySQL 演练、性能验证、发布与回退手册 |

所有命令从仓库根目录执行。先在开发分支补失败测试，再实现并回归。测试使用合成数据，集成测试仅连接专用空库。下文的 `uv run python -m pytest` 命令沿用仓库的 pytest 配置。

### Task 1　建立可重复升级的表结构

**Files**

- 修改 `api/db/db_models.py`
- 新建 `api/db/channel_storage_migration.py`、`test/integration/channel_storage/conftest.py`
- 测试 `test/unit_test/api/db/test_channel_storage_schema.py`、`test/integration/channel_storage/test_schema.py`

**Interfaces**

- 使用 `init_database_tables()` 和 `migrate_db()` 现有入口。
- 提供 `ConversationMessage`、`ConversationReference` 和 `ensure_channel_schema(db: Database) -> None`。集成夹具 `mysql_db` 返回隔离库的 Peewee 数据库对象。

- [ ] **1.1** 写 `test_upgrade_twice_preserves_legacy_json`，对旧库连续执行两次升级，断言 `assert (parent.storage_mode, parent.next_turn_seq) == ("legacy", 1)`，并比较原始 JSON 摘要。
- [ ] **1.2** 写 `test_unique_turn_role_and_nullable_business_key`，两条空业务键通过，重复正式回答和相同主体的稳定业务键均抛出 `IntegrityError`。
- [ ] **1.3** 运行 `uv run python -m pytest test/unit_test/api/db/test_channel_storage_schema.py`，预期新模型导入失败。
- [ ] **1.4** 在 `db_models.py` 定义上表字段和索引。正文使用可容纳约定字节预算的长文本类型，引用分片使用二进制列。对旧库补齐数据库侧默认值，旧进程省略新增列仍能插入。
- [ ] **1.5** 在新迁移模块按列和索引逐项检测。覆盖 `init_database_tables` 先创建缺失表再执行 `migrate_db` 的顺序，兼容已有表缺索引的情况。升级失败需显式报告，禁止进入切换流程。
- [ ] **1.6** 让 `mysql_db` 仅接受显式 `HR_PI_TEST_MYSQL_DSN` 且库名以 `hr_pi_test_` 开头的专用空库。禁用默认应用连接回退，在同一测试结束时仅清理夹具创建的对象。
- [ ] **1.7** 运行 `uv run python -m pytest test/unit_test/api/db/test_channel_storage_schema.py test/integration/channel_storage/test_schema.py`，新建、旧库升级、重入、约束和旧写入兼容用例均须通过。

```bash
git add api/db/db_models.py api/db/channel_storage_migration.py test/unit_test/api/db/test_channel_storage_schema.py test/integration/channel_storage/{conftest,test_schema}.py
git commit -m "feat(db): add channel message and reference storage schema"
```

### Task 2　把引用拆成有大小上限的记录

**Files**

- 新建 `api/db/services/channel_reference_store.py`
- 测试 `test/unit_test/api/db/services/test_channel_reference_store.py`、`test/integration/channel_storage/test_packet_budget.py`

**Interfaces**

- 使用 `ConversationReference` 和 `mysql_db`。
- 提供 `encode_reference(answer_id: str, reference: dict) -> Iterator[dict]`、`write_reference(answer_id: str, reference: dict) -> None`、`read_references(answer_ids: list[str]) -> dict[str, dict]`、`replace_evidence(answer_id: str, chunk_ids: list[str]) -> bool`。写入加入调用者的事务。

- [ ] **2.1** 写 `test_round_trip_large_single_chunk`。用中文、表情、引号和反斜杠构造单个超过 4 MiB 的 chunk，附加 `doc_aggs / used_chunk_ids / pi_document / pi_export` 和未知字段。断言 `assert read_references([aid])[aid] == original`。
- [ ] **2.2** 写 `test_missing_part_fails_closed` 和 `test_evidence_update_preserves_chunks`。删一片必须抛出完整性错误，补写证据时其他分片摘要不变。
- [ ] **2.3** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_reference_store.py`，预期缺少编解码模块。
- [ ] **2.4** 将 `chunks`、`doc_aggs` 按元素分别编码，`used_chunk_ids` 独立编码，其他键及空数组存在信息归入 `meta`。按 UTF-8 字节切分，建议每片 48 KiB，便于使用 MySQL 普通 BLOB 列，先拼回字节再解码。校验分片连续性、数量和每个逻辑项的 SHA-256。
- [ ] **2.5** 对单条 SQL 与批量写入使用同一预算，建议上限 `min(1 MiB, 会话 max_allowed_packet / 2)`。按驱动最终转义后的字节数分批，监测只采集长度，禁止用一次 `insert_many` 拼回整轮引用。读路径按回答和分片键分页，禁止聚合为一条巨型数据库结果。
- [ ] **2.6** 在专用 MySQL 的全局及新连接均为 4 MiB 时运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_reference_store.py test/integration/channel_storage/test_packet_budget.py`，断言实际最大 SQL 字节数在预算内，整轮往返一致。

```bash
git add api/db/services/channel_reference_store.py test/unit_test/api/db/services/test_channel_reference_store.py test/integration/channel_storage/test_packet_budget.py
git commit -m "feat(chat): persist ordered references in bounded writes"
```

### Task 3　实现逐轮写入、并发控制与重试

**Files**

- 新建 `api/db/services/channel_turn_store.py`
- 测试 `test/unit_test/api/db/services/test_channel_turn_store.py`、`test/integration/channel_storage/test_claims.py`

**Interfaces**

- 使用 `ConversationMessage`、`write_reference(answer_id: str, reference: dict) -> None`。
- 定义不可变 `ActorScope(tenant_id: str, dialog_id: str, account_id: str, conversation_id: str, sender_id: str)` 和 `Claim(status: Literal["skip", "wait", "run"], turn_id: str | None, turn_seq: int | None)`。
- 提供 `claim(scope: ActorScope, question: dict, attempt: str) -> Claim`、`finish(scope: ActorScope, turn_id: str, attempt: str, answer: dict, reference: dict) -> str | None`、`release(scope: ActorScope, turn_id: str, attempt: str, failure_stage: str | None = None) -> None`。`finish` 仅向获得发送权的调用返回回答主键。

- [ ] **3.1** 写 `test_redelivery_and_expired_owner`，同业务 ID 换请求 ID 后复用原轮，两个独立连接争抢只允许一个 `run`。租约到期后新任务接管，断言 `assert finish(scope, tid, old_attempt, answer, {}) is None`。
- [ ] **3.2** 写 `test_one_question_one_reply`、`test_other_sender_can_run`、`test_cancel_waiting_and_late_retry`，覆盖回复指向错误会话、同人排队、不同人并行、取消清理、新问题运行后旧重试失效。
- [ ] **3.3** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_turn_store.py`，预期缺少 `claim`。
- [ ] **3.4** 在短事务内锁定父行并复核模式、归属和业务键。首次领取才分配 `turn_seq` 并递增计数器。为问题生成独立 ID，保留原始逻辑轮次 ID。等待和接管复用已有问题，已提交回答的事件直接跳过。
- [ ] **3.5** 在提交事务中校验主体、问题角色、轮次、`claim_id` 与有效期，创建独立回答并指回同轮问题。原子写入回答、引用及 `sending / pending` 状态。约束冲突或事务结果不确定时先回读，禁止凭异常再次外发。对超过单条预算的入站正文在调用模型前返回明确的长度提示并记录原因，旧数据遇到这种情况保留原样并阻止切换。
- [ ] **3.6** 仅在确认引用写入失败且事务已完整回滚时，在同一有效租约下重试纯文本并标 `omitted`。正文也超过预算时保留失败阶段，走可持久化的短提示，禁止静默截断。测试整库写失败时不发布未保存的最终文本。
- [ ] **3.7** 让 `release` 只释放本次尝试。取消或失败保留阶段，已生成答案只结束执行状态。超时的发送任务保留回答并将无确证回执转为 `unknown`，不得重新领取发送权。
- [ ] **3.8** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_turn_store.py test/integration/channel_storage/test_claims.py`，要求 MySQL 双连接争抢、回滚、超时、断线重试全部通过。

```bash
git add api/db/services/channel_turn_store.py test/unit_test/api/db/services/test_channel_turn_store.py test/integration/channel_storage/test_claims.py
git commit -m "feat(chat): claim and commit one fenced answer per channel turn"
```

### Task 4　接入现有企微流程，按需读取历史

**Files**

- 新建 `api/db/services/channel_turn_history.py`
- 修改 `api/db/services/conversation_service.py`、`api/channels/bootstrap.py`
- 测试 `test/unit_test/api/db/services/test_channel_turn_history.py`、`test/unit_test/api/channels/test_bootstrap.py`、`test/unit_test/api/db/services/test_conversation_service_evidence.py`

**Interfaces**

- 使用任务 3 的 `ActorScope`、`Claim`、`claim / finish / release` 和任务 2 的 `read_references / replace_evidence`。
- 提供 `history_for_claim(scope: ActorScope, owned: Claim) -> tuple[list[dict], list[dict]]`、`page_turns(scope: ActorScope, before_seq: int | None, limit: int = 50) -> list[dict]`。保留 `answer_claimed` 对 `(status, messages, references)` 的约定。

- [ ] **4.1** 写 `test_interleaved_group_history_is_scoped`、`test_current_question_is_last_even_after_takeover` 和 `test_pi_toggle_keeps_rows`。断言 `assert [m["id"] for m in messages] == [t1, t1, t2]`，另一人的文档、导出任务及引用均不可见。
- [ ] **4.2** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_turn_history.py test/unit_test/api/channels/test_bootstrap.py`，预期行存储路径尚未接入。
- [ ] **4.3** 在可信事件通过 `bootstrap.py` 现有检查后构造 `ActorScope`。保留 `get_or_create_for_channel` 的新旧会话 ID 查找和对话绑定校验。优先只查父行元数据，遇到 `rows` 必须使用新路径，身份不再匹配时拒绝访问，防止回写冻结的 JSON。
- [ ] **4.4** 领取时在同一父行锁内决定读写路径，防止切换时使用过期模式。`skip` 返回空列表，`wait` 返回自己持有的问题，`run` 查询当前问题和之前最多三轮合格历史。保留 `asyncio.shield`、取消后等待领取完成再释放的行为。
- [ ] **4.5** 仅在传给 `actor_messages`、`_select_channel_history` 和 `PiHistory.from_conversation` 的兼容对象中，将两条消息的 `id` 与引用的 `message_id` 映射为 `turn_id`。真实消息主键保持独立。按当前授权重新校验文档与图片范围。
- [ ] **4.6** 为排查工具提供按 `turn_seq` 的游标分页，单页最多 50 轮，查询引用需显式指定已授权回答。旧证据更新接口按存储模式路由，新路径用原主体、轮次和回答主键定位，拒绝过期或跨轮补写。
- [ ] **4.7** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_{channel_turn_history,conversation_service_channel_binding,conversation_service_evidence,hr_pi_service,hr_pi_session_turns}.py test/unit_test/api/channels/test_bootstrap.py`，断言近四轮、30 分钟切分、引用标记、Pi 开关和旧会话均通过。

```bash
git add api/db/services/{channel_turn_history,conversation_service}.py api/channels/bootstrap.py test/unit_test/api/db/services/test_{channel_turn_history,conversation_service_evidence}.py test/unit_test/api/channels/test_bootstrap.py
git commit -m "feat(chat): route channel history by storage mode and verified actor"
```

### Task 5　记录最终回答结果与企微文本回执

**Files**

- 修改 `api/db/services/hr_pi_tools.py`、`api/db/services/hr_pi_service.py`、`api/db/services/dialog_service.py`、`api/db/services/channel_turn_store.py`
- 修改 `api/channels/core/base.py`、`api/channels/wecom/channel.py`、`api/channels/bootstrap.py`
- 测试 `test/unit_test/api/channels/test_wecom_channel.py`、`test/unit_test/api/channels/test_bootstrap.py`、`test/unit_test/api/db/services/test_hr_pi_service.py`、`test/unit_test/api/db/services/test_channel_turn_store.py`

**Interfaces**

- 使用任务 3 的 `finish(scope: ActorScope, turn_id: str, attempt: str, answer: dict, reference: dict) -> str | None` 返回的回答主键，`answer["result_kind"]` 传递最终结果。`send_attempt_id` 使用该轮成功提交时的 `attempt`。
- 提供 `record_delivery(answer_id: str, attempt: str, state: str, code: str | None = None) -> bool`。`OutgoingMessage` 新增可空 `on_text_result: Callable[[str, str | None], Awaitable[None]] | None`，默认关闭。

- [ ] **5.1** 写 `test_insufficient_but_acknowledged`、`test_ack_precedes_attachment_error`、`test_bad_or_missing_ack_is_not_success`。断言 `assert (answer.result_kind, answer.delivery_state) == ("insufficient", "acknowledged")`，再模拟图片失败，文本状态不变。
- [ ] **5.2** 写 `test_no_resend_after_ack_write_failure`，覆盖发送后进程退出、超时、重复回执、迟到的旧尝试及重投，断言 `assert final_text_calls == 1`。
- [ ] **5.3** 运行 `uv run python -m pytest test/unit_test/api/channels/test_{wecom_channel,bootstrap}.py -k 'ack or delivery or insufficient'`，预期缺少持久化回执。
- [ ] **5.4** 在 `ToolResult`、`reply_events` 和 `dialog_service.py` 最终分支设置内部结果码，覆盖正常生成、澄清、依据不足与故障短提示。仅把最终结果传给保存层，保持公开响应格式，禁止按文案猜分类。
- [ ] **5.5** 在 `send_stream(finish=True)` 与 `_send_websocket_message` 验证成功回包后、附件开始前触发文本回调。流式占位、增量和单独的图片回包均不计入。HTTP 文本发送须取得明确成功码。显式错误记 `rejected`，超时、断线、格式错误或缺回执记 `unknown`。
- [ ] **5.6** 按回答及发送尝试条件更新，成功回执不可被后续失败覆盖。回执写库失败只重试写状态并告警，不重发文本。释放或巡检时将过期 `pending` 转为 `unknown`。记录附件结果时独立处理部分失败。兼容版本在旧路径也采集同口径的匿名文本回执指标，便于灰度比较。
- [ ] **5.7** 运行 `uv run python -m pytest test/unit_test/api/channels/test_{wecom_channel,bootstrap}.py test/unit_test/api/db/services/test_{hr_pi_service,channel_turn_store,dialog_service_final_answer}.py`，验证流式、非流式、系统提示、回执写失败及附件失败场景全部通过。

```bash
git add api/db/services/{hr_pi_tools,hr_pi_service,dialog_service,channel_turn_store}.py api/channels/{core/base,wecom/channel,bootstrap}.py test/unit_test/api/channels/test_{wecom_channel,bootstrap}.py test/unit_test/api/db/services/test_{hr_pi_service,channel_turn_store}.py
git commit -m "feat(wecom): persist final text receipts separately from answer outcomes"
```

### Task 6　转换活跃记录和历史归档

**Files**

- 新建 `api/db/services/channel_history_import.py`
- 测试 `test/unit_test/api/db/services/test_channel_history_import.py`

**Interfaces**

- 使用任务 2 的 `encode_reference` 和任务 3 的身份编码规则。
- 提供 `normalize_history(parent: dict, pages: Iterable[dict], tenant_id: str, account_id: str) -> Iterator[ImportedTurn]`。`ImportedTurn` 包含 `question: dict`、`answer: dict | None`、`reference: dict | None` 和 `source_key: str`。`audit_history(parent: dict, pages: Iterable[dict]) -> ImportReport` 返回计数、摘要、异常类别和阻断项。

- [ ] **6.1** 写 `test_mixed_archives_and_missing_ids`。合成普通历史页、`:legacy` 页、开场白、无 ID 问题、孤立回答、无主引用和活跃页。断言 `assert source_questions == imported_questions`，未知主体对应的记录不会进入任何人的模型历史。
- [ ] **6.2** 写 `test_duplicate_id_never_guesses_answer`、`test_legacy_finished_has_no_ack` 和 `test_replay_is_deterministic`。两次转换结果的主键、顺序、正文和引用摘要一致，旧 `finished` 不能产生 `acked_at`。
- [ ] **6.3** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_channel_history_import.py`，预期缺少转换模块。
- [ ] **6.4** 从已核实的目标助手、机器人绑定和真实父会话 ID 出发，只接纳同 `dialog_id` 下名称严格等于 `channel-history:{parent_id}` 或 `channel-history:{parent_id}:legacy` 的页。验证旧哈希会话仍归属该助手。来源有歧义的整会话留在旧模式。
- [ ] **6.5** 依可证实的归档先后、页内数组下标和活跃尾部排序。并列时间无法判定的历史保留来源位置并报告顺序不确定，禁止把随机主键顺序当作对话时间。最近有效窗口排序不确定时阻止切换。
- [ ] **6.6** 能唯一匹配时，沿用旧 `message.id` 作为逻辑轮次键，并以 `reference.message_id` 找到该轮回答。旧轮次 ID 格式超过新列长度或重复时使用确定性替代键，原值留在旧快照，禁止直接截断。新主键按父会话、来源行、原下标和角色确定性生成。缺 ID 的问题单独保留，缺主体的 `actor_key` 为空，缺时间的 `event_at` 为空。业务事件出现冲突时暂停该会话迁移。
- [ ] **6.7** 开场白、孤立回答和不明确的引用保留在只读原记录，报告来源位置、数量与校验摘要。禁止归到最近问题。受影响的旧页随原会话执行访问控制和删除策略。过期的旧 `running` 记录无答案时标为中断，有答案的旧 `sending` 保留回答并标回执未知。
- [ ] **6.8** 重跑 `uv run python -m pytest test/unit_test/api/db/services/test_channel_history_import.py`，核对每类原记录数量等于已转换数加可定位的保留数，问题计数差异为零。

```bash
git add api/db/services/channel_history_import.py test/unit_test/api/db/services/test_channel_history_import.py
git commit -m "feat(chat): normalize active and archived channel turns deterministically"
```

### Task 7　以单个会话为单位安全切换

**Files**

- 新建 `tools/scripts/migrate_channel_history.py`
- 修改 `api/db/services/channel_history_import.py`、`api/db/services/conversation_service.py`
- 测试 `test/integration/channel_storage/test_cutover.py`

**Interfaces**

- 使用 `audit_history`、`normalize_history`、`write_reference` 和任务 4 的模式路由。
- 提供 `prepare(parent_id: str) -> ImportReport`、`verify(parent_id: str) -> ImportReport`、`promote(parent_id: str, source_digest: str) -> bool`。命令行按显式目标和动作执行，默认只读，核对失败返回非零退出码。

- [ ] **7.1** 写 `test_cutover_races_new_question_or_paging`、`test_resume_after_half_batch` 和 `test_live_lease_blocks_promotion`。在预填充后插入新问题、触发归档或补写证据，断言 `assert promote(cid, old_digest) is False`，旧路径仍能读到这次修改。
- [ ] **7.2** 写 `test_replay_after_promotion_cannot_overwrite_new_turn`。切换后再发一轮并重复运行导入命令，断言新回答原样保留且旧 JSON 摘要不变。
- [ ] **7.3** 运行 `uv run python -m pytest test/integration/channel_storage/test_cutover.py`，预期缺少切换接口。
- [ ] **7.4** 实现 `audit`。校验目标租户、助手及机器人，按会话生成清单。用一致性快照流式计算父行消息、引用、归档成员及内容的有序摘要。将报告留在受限目录，仅输出统计、脱敏标识及摘要。
- [ ] **7.5** 实现 `prepare`。同会话的导入进程互斥，每批在父行锁内核实父行存在且仍为 `legacy`，再按确定性 ID 写入暂存数据。线上仍只读写 JSON。中断可重跑，来源发生变化时清理该会话未启用的暂存行并重建。严禁清理 `rows` 数据。
- [ ] **7.6** 实现 `verify`。逐轮比对问题、可关联回答、引用顺序及摘要、最后四条有效问题的上下文、业务去重键和报表时间桶。存在未解释差异时拒绝切换。检查原始数据中可追溯的未配对项清单。
- [ ] **7.7** 实现 `promote`。保持导入互斥，在新事务锁定父行，重查当前源摘要、归档集合、旧路径有效租约及核对结果。所有旧归档变更共用父行锁。建议单次持有父行锁的预算为 1 秒，超过时回滚并在空闲时段重试。归档较多时可在锁外逐页核对内容，锁内复核父行摘要、不可变归档的成员和版本。满足条件才原子设置归档父键、`next_turn_seq = max(turn_seq) + 1` 和 `storage_mode = rows`，空会话从 1 开始。
- [ ] **7.8** 将可迁移目标限制在显式会话清单。新增 `HR_PI_ROWS_PERCENT` 和 `HR_PI_ROWS_GROUPS`，缺失或无效时均按 0 处理。新建会话按目标助手及稳定会话 ID 分桶决定初始模式，群聊另受群聊开关约束，首次创建后以库内模式为准。对旧会话加比例不会自动跳过回填。
- [ ] **7.9** 重跑 `uv run python -m pytest test/integration/channel_storage/test_cutover.py`，要求重跑、并发提交、归档变化、删除竞争和进程中断均无数据丢失或双写。

```bash
git add tools/scripts/migrate_channel_history.py api/db/services/{channel_history_import,conversation_service}.py test/integration/channel_storage/test_cutover.py
git commit -m "feat(chat): verify and promote staged channel history per conversation"
```

### Task 8　统一统计、访问边界和删除行为

**Files**

- 修改 `api/db/services/chat_analytics_service.py`、`api/db/services/conversation_service.py`、`api/db/joint_services/user_account_service.py`、`api/apps/restful_apis/chat_api.py`
- 测试 `test/unit_test/api/db/services/test_chat_analytics_service.py`、`test/unit_test/api/apps/restful_apis/test_hr_pi_session_routes.py`、`test/integration/channel_storage/test_lifecycle.py`

**Interfaces**

- 使用 `page_turns(scope: ActorScope, before_seq: int | None, limit: int = 50) -> list[dict]`。保持 `ChatAnalyticsService.dashboard`、`ConversationService.delete_by_id`、`ConversationService.delete_by_ids` 现有外部调用和返回口径。
- 提供 `iter_channel_question_times(dialog_ids: list[str]) -> Iterator[tuple[str, int | None]]` 和 `delete_channel_history(parent_id: str) -> bool`。

- [ ] **8.1** 写 `test_mixed_mode_counts_once`，同一批数据经历旧模式、预填充和切换后保持 `assert before == staged == promoted`。涵盖时间缺失、跨日、重投、Web 及 `API4Conversation`。
- [ ] **8.2** 写 `test_web_user_cannot_edit_channel_snapshot`、`test_delete_during_backfill`、`test_account_delete_cleans_children`，验证越权读写被拒绝，删除后问题、回答、引用、归档和暂存数据全部清空。
- [ ] **8.3** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_chat_analytics_service.py test/integration/channel_storage/test_lifecycle.py`，预期现有统计取到旧快照或遗漏新问题。
- [ ] **8.4** 在同一读快照内分别处理两种来源。`legacy` 仍读原 JSON 和归档，`rows` 仅取 `role=user` 的问题时间，排除冻结的父行和对应归档。保留 `iter_user_questions` 的可靠回答时间回退和未知时间口径。查询按游标分批，不拉取回答正文与引用。
- [ ] **8.5** 复核 `chat_api.py` 的列表、详情、重命名、编辑、重生成及删除入口。沿用已有授权范围，阻止借会话 ID 访问企微记录、直接修改旧快照或把迁移字段作为公开会话接口字段返回。
- [ ] **8.6** 在 `ConversationService` 统一单删和批删。锁定已授权父行，按引用、消息、归档、父行的顺序清理，失败回滚。账号清理按 ID 分批取数，避免 `get_all_conversation_by_dialog_ids` 加载全部 JSON。删除后迟到的投递回调和导入任务应直接退出。若相同企微会话 ID 被重新创建，先比对父行创建时间及源摘要，拒绝旧批次继续写入。
- [ ] **8.7** 运行 `uv run python -m pytest test/unit_test/api/db/services/test_chat_analytics_service.py test/unit_test/api/apps/restful_apis/test_hr_pi_session_routes.py test/integration/channel_storage/test_lifecycle.py`，要求计数、权限、单删、账号清理和并发删除用例全部通过。

```bash
git add api/db/services/{chat_analytics_service,conversation_service}.py api/db/joint_services/user_account_service.py api/apps/restful_apis/chat_api.py test/unit_test/api/db/services/test_chat_analytics_service.py test/unit_test/api/apps/restful_apis/test_hr_pi_session_routes.py test/integration/channel_storage/test_lifecycle.py
git commit -m "fix(chat): count each question once and clean up channel history on deletion"
```

### Task 9　验证容量、故障恢复及发布回退

**Files**

- 新建 `docs/guides/hr-pi-conversation-storage.md`
- 测试 `test/integration/channel_storage/test_long_history.py`、`test/integration/channel_storage/test_recovery.py`

**Interfaces**

- 使用任务 7 的 `audit / prepare / verify / promote` 命令和任务 8 的统计、删除入口。
- 交付与应用版本绑定的兼容回退版本、分批放量步骤、验收数据表及故障操作手册。以下门槛为建议初值，压测后记录最终基线。

- [ ] **9.1** 先写 `test_10000_turns_keep_writes_bounded`，在 10、1000、10000 轮三个检查点写入相同大小的新问题、回答和引用，捕获实际数据库语句的字节数、耗时及查询计划。断言 `assert historical_json_updates == 0`。
- [ ] **9.2** 写 `test_revert_compatible_release_keeps_tail`。预填充后切换，新增问题，发送时中断，再以兼容版本启动并重投。断言最后一轮可查、回执为未知、没有第二次发送。另测上一版仅支持 JSON 的程序不能被选作回退版本。
- [ ] **9.3** 先运行 `uv run python -m pytest test/integration/channel_storage/test_{long_history,recovery}.py`，用原 JSON 写入路径作对照，确认用例能识别整段重写和过期快照。
- [ ] **9.4** 在隔离 MySQL 完成同一负载的新路径演练。检查 `EXPLAIN` 命中主体历史及去重索引，取最近四轮不扫描全部档案，单次写量随本轮内容变化。在操作手册记录兼容版本号、数据量、样本数、P95 和最大 SQL 字节数。
- [ ] **9.5** 在预发布环境演练备份恢复、灰度、停止扩量、兼容版本回退、重新启动和按会话复核。验证回退版本能接住新消息并延续同一轮次序号。失败时修复对应任务并重复演练。
- [ ] **9.6** 运行下列完整回归。集成用例不得因环境缺失被跳过，记录通过数、失败数、跳过数和每项门槛的实测值。

```bash
uv run python -m pytest test/unit_test/api/db/test_channel_storage_schema.py \
  test/unit_test/api/db/services/test_{channel_reference_store,channel_turn_store,channel_turn_history,channel_history_import}.py \
  test/unit_test/api/db/services/test_{conversation_service_channel_binding,conversation_service_evidence,chat_analytics_service}.py \
  test/unit_test/api/db/services/test_{hr_pi_service,hr_pi_session_turns,hr_pi_evidence,dialog_service_final_answer}.py \
  test/unit_test/api/channels/test_{bootstrap,wecom_channel}.py \
  test/unit_test/api/apps/restful_apis/test_hr_pi_session_routes.py \
  test/integration/channel_storage
git add docs/guides/hr-pi-conversation-storage.md test/integration/channel_storage/test_{long_history,recovery}.py
git commit -m "test(chat): verify packet limits long histories and compatible rollback"
```

## 迁移与上线操作单

### 切换前

- [ ] **数据库负责人** 核对 `@@global.max_allowed_packet`、`@@session.max_allowed_packet`、表大小和索引，估算暂存与备份空间。对脱敏副本执行一次完整恢复，核对两类旧归档及活跃记录。
- [ ] **后端负责人** 先做增量 DDL，再部署可读写两种格式的兼容版本。所有 API 进程、企微工作进程及维护脚本切到兼容版本后再启用迁移。记录可回退的制品版本，禁止旧进程继续整行写 JSON。
- [ ] **值班负责人** 保持新会话比例 `HR_PI_ROWS_PERCENT=0`，群聊开关 `HR_PI_ROWS_GROUPS=0`。两个配置均为待新增项。采集旧路径最近一个完整工作日的响应耗时、写库耗时、回执未知数、失败阶段分布和报表计数作为基线。没有回执证据的历史样本单列。

### 单会话演练命令

以下是任务 7 要交付的 CLI 契约。由受限运行环境提供目标会话和租户、助手、机器人配置。`audit` 和 `verify` 只读，`prepare` 写入暂存行，只有 `promote` 改变在线读写来源。

```bash
uv run python -m tools.scripts.migrate_channel_history audit --conversation-id "$CONVERSATION_ID"
uv run python -m tools.scripts.migrate_channel_history prepare --conversation-id "$CONVERSATION_ID"
uv run python -m tools.scripts.migrate_channel_history verify --conversation-id "$CONVERSATION_ID"
uv run python -m tools.scripts.migrate_channel_history promote --conversation-id "$CONVERSATION_ID" --source-digest "$VERIFIED_DIGEST"
```

`VERIFIED_DIGEST` 取自本次 `verify` 输出。单会话核对报告必须列出来源页数、问题数、关联回答数、缺失回答数、引用数、原样保留项、冲突项、未知投递数、当前有效窗口摘要与业务键冲突数。源变化时从 `audit` 重来，失败的会话继续用旧路径。

### 放量与验收

建议先用内部测试私聊跑通一次“提问、追问、图片、同业务 ID 重投、重启后追问”，再选择一个含多页归档的长会话。已有会话分批执行上述命令，新会话按稳定会话 ID 分桶，从 5% 到 25% 再到 100%。每档至少观察一个业务高峰且累计 50 轮真实问答，样本不足时延长观察。群聊通过交错发言与身份隔离验证后单独从小范围开始。

| 检查项 | 建议通过条件 | 未达到时 |
| --- | --- | --- |
| 数据核对 | 问题数、可关联回答、引用摘要、最后有效窗口、统计桶差异均为 0。所有例外有来源可追溯 | 阻止该会话切换 |
| 隔离与幂等 | 串人、跨轮引用、重复最终文本、重复计数、已删数据恢复均为 0 | 任一出现即停止扩量并隔离受影响会话 |
| 写入容量 | 4 MiB 环境跑完一万轮，超包次数为 0，最大 SQL 在任务 2 预算内。相同负载下每轮写入字节数无随历史增长趋势 | 停止扩量并定位具体语句类型 |
| 延迟与投递 | 同等并发下写库 P95 较基线增幅不超过 20%。新旧两组用相同回执采集口径比较，平台拒绝和结果未知分别核查 | 任一指标异常先暂停，排除问答类型、样本量和企微故障影响后再继续 |
| 监控 | 每批切换后即时核对，前 1 小时每 5 分钟检查一次，之后连续覆盖 24 小时。告警按执行阶段、回执、引用降级和附件结果拆分 | 每次异常保留脱敏轮次标识、版本、错误码和处置记录 |

### 回退与收尾

1. **尚未切换**　停止导入。`legacy` 仍持有完整历史，核对后仅清理未启用的暂存行。
2. **已有会话切换**　将新会话比例归零，停止 `promote`，回退到已演练的双格式兼容版本。已迁移会话继续使用 `rows`，保留新问题、回答、引用、回执和去重键。切换 Pi 开关不改变存储路径。
3. **新表不可用**　暂停受影响会话的处理并告警，保留可恢复事件和去重标识。先修复或恢复新表，再核对最后一轮及回执。不得把 `storage_mode` 直接改回 `legacy`，不得用旧 JSON 覆盖切换后的新消息。回执未知的最终文本不自动补发。
4. **恢复验证**　核对切换后的所有新增轮次、最后一次有效上下文、重复事件跳过行为与统计结果，再恢复流量。此次首发保留旧字段及归档。旧快照清理另行评审，执行原有数据保留和用户删除要求，未完成映射的数据须先有可核查的去向。

**完成条件**　完成 9 项任务的回归与回退演练，在目标范围内完成核对和分批切换，连续观察 24 小时满足验收门槛。交付测试记录、迁移差异清单、可回退版本及值班手册。
